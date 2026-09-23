"""Real Claude Code -> real LiteLLM gateway container -> fake OpenAI-compatible server.

Needs Docker and the gateway image (docker build --target gateway -t matrix-claude-bot-gateway:dev).
Run: uv run pytest -m gateway tests/gateway
"""

from __future__ import annotations

import asyncio
import os
import shutil
import socket
import subprocess
import time

import aiohttp
import pytest
import yaml
from aiohttp.test_utils import TestServer

from matrix_claude_bot import profiles
from matrix_claude_bot.agent import AgentRequest, ClaudeRunner
from matrix_claude_bot.botconfig import parse_bot_config
from matrix_claude_bot.config import Config
from matrix_claude_bot.state import State, thread_key
from tests.gateway.fakeopenai import REPLY, FakeOpenAI

pytestmark = pytest.mark.gateway
IMAGE = os.environ.get("GATEWAY_IMAGE", "matrix-claude-bot-gateway:dev")
GATEWAY_KEY = "sk-gateway-test-key"
UPSTREAM_KEY = "sk-upstream-test-key"


async def docker(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    return await asyncio.to_thread(
        subprocess.run, ["docker", *args], capture_output=True, text=True, check=check
    )


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
async def stack(tmp_path):
    if shutil.which("docker") is None:
        pytest.skip("docker not available")
    fake = FakeOpenAI(UPSTREAM_KEY)
    upstream_port = free_port()
    server = TestServer(fake.app(), host="0.0.0.0", port=upstream_port)
    await server.start_server()
    gw_port = free_port()
    config = {
        "gateway": {"url": f"http://127.0.0.1:{gw_port}", "key": {"secret": "GATEWAY_KEY"}},
        "models": {
            "gpt": {
                "type": "openai",
                "model": "fake-model",
                "base_url": f"http://127.0.0.1:{upstream_port}/v1",
                "api_key": {"secret": "UPSTREAM_KEY"},
            }
        },
        "profiles": {"default": {"models": ["gpt"]}},
    }
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "bot.yaml").write_text(yaml.safe_dump(config))
    name = f"gw-test-{gw_port}"
    await docker(
        "run",
        "-d",
        "--rm",
        "--name",
        name,
        "--network",
        "host",
        "-v",
        f"{cfg_dir}:/config:ro",
        "-e",
        f"GATEWAY_PORT={gw_port}",
        "-e",
        f"GATEWAY_KEY={GATEWAY_KEY}",
        "-e",
        f"UPSTREAM_KEY={UPSTREAM_KEY}",
        IMAGE,
        check=True,
    )
    try:
        deadline = time.monotonic() + 120
        async with aiohttp.ClientSession() as s:
            while time.monotonic() < deadline:
                try:
                    async with s.get(f"http://127.0.0.1:{gw_port}/health/liveliness") as r:
                        if r.status == 200:
                            break
                except aiohttp.ClientError:
                    pass
                await asyncio.sleep(1)
            else:
                logs = await docker("logs", name)
                pytest.fail(f"gateway didn't start:\n{logs.stdout}\n{logs.stderr}")
        yield config, fake, gw_port
    finally:
        await docker("rm", "-f", name)
        await server.close()


async def test_gateway_requires_its_key(stack):
    _, fake, gw_port = stack
    body = {"model": "gpt", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
    async with aiohttp.ClientSession() as s:
        async with s.post(f"http://127.0.0.1:{gw_port}/v1/messages", json=body) as r:
            assert r.status == 401
        assert fake.requests == []
        async with s.post(
            f"http://127.0.0.1:{gw_port}/v1/messages",
            json=body,
            headers={"Authorization": f"Bearer {GATEWAY_KEY}", "anthropic-version": "2023-06-01"},
        ) as r:
            assert r.status == 200, await r.text()
            data = await r.json()
    assert data["content"][0]["text"] == REPLY
    assert fake.requests[-1]["auth"] == f"Bearer {UPSTREAM_KEY}"


async def test_claude_code_through_gateway(stack, tmp_path, monkeypatch):
    config, fake, _ = stack
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-must-not-leak")
    bot = parse_bot_config(config, {"GATEWAY_KEY": GATEWAY_KEY})  # bot never has UPSTREAM_KEY
    cfg = Config(
        "http://hs",
        "@bot:x",
        "bot",
        "@a:x",
        work_dir=tmp_path,
        max_turns=2,
        claude_cli_path=os.environ.get("CLAUDE_CLI_PATH"),
    )
    state = State(":memory:")
    key = thread_key("!r:x", "$t")
    settings = profiles.resolve(bot, state, "!r:x", key, review=False)
    workdir = tmp_path / "threads" / "t"
    workdir.mkdir(parents=True)
    result = await asyncio.wait_for(
        ClaudeRunner(cfg, bot).run(
            AgentRequest(key, "[@a:x] say hello", None, False, workdir, settings=settings)
        ),
        180,
    )
    assert result.error is None, result
    assert REPLY in (result.text or "")
    assert fake.requests, "upstream never called"
    assert all(r["auth"] == f"Bearer {UPSTREAM_KEY}" for r in fake.requests)
    assert all("sk-ant-must-not-leak" not in str(r) for r in fake.requests)
    assert {r["body"]["model"] for r in fake.requests} == {"fake-model"}
