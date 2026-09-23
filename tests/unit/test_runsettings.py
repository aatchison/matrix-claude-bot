import json
import subprocess
import sys
from pathlib import Path

import pytest

from matrix_claude_bot import profiles
from matrix_claude_bot.agent import AgentRequest, ClaudeRunner, path_allowed
from matrix_claude_bot.botconfig import parse_bot_config
from matrix_claude_bot.config import Config
from matrix_claude_bot.mcp_launch import filtered_env, parse
from matrix_claude_bot.runsettings import (
    ALIAS_VARS,
    CREDENTIAL_VARS,
    mcp_config,
    mcp_tool_allowed,
    run_env,
)
from matrix_claude_bot.state import State, thread_key
from tests.unit.test_profiles import BOT_YAML, ENV

BOT = parse_bot_config(
    {
        **BOT_YAML,
        "mcp_servers": {
            **BOT_YAML["mcp_servers"],
            "k8s": {
                "type": "stdio",
                "command": "npx",
                "args": ["-y", "kube"],
                "env": {"KUBE_TOKEN": {"secret": "RT"}},
                "tools": ["*"],
            },
            "docs": {
                "type": "http",
                "url": "https://docs",
                "headers": {"Authorization": "Bearer ${secret:RT}"},
                "tools": ["search"],
                "allow_in_reviews": True,
            },
        },
        "subagents": {
            **BOT_YAML["subagents"],
            "fast": {
                "description": "d",
                "prompt": "p",
                "tools": ["Read", "WebFetch"],
                "model": "sonnet",
            },
            "gw": {"description": "d", "prompt": "p", "tools": ["Read"], "model": "gpt"},
        },
        "profiles": {
            **BOT_YAML["profiles"],
            "ops": {
                **BOT_YAML["profiles"]["ops"],
                "subagents": ["k8s-expert", "reader", "fast", "gw"],
            },
        },
    },
    ENV,
)
PROCESS = {"ANTHROPIC_API_KEY": "sk-ant-real", "CLAUDE_CODE_OAUTH_TOKEN": "oauth-real"}


def test_run_env_default_endpoint_keeps_process_credentials():
    env = run_env(BOT.models["opus"], BOT.gateway, PROCESS)
    assert set(CREDENTIAL_VARS) <= set(env)
    assert env["ANTHROPIC_API_KEY"] == "sk-ant-real"
    assert env["ANTHROPIC_BASE_URL"] == "" and env["ANTHROPIC_AUTH_TOKEN"] == ""
    assert run_env(None, BOT.gateway, PROCESS)["ANTHROPIC_API_KEY"] == "sk-ant-real"


def test_run_env_router_never_carries_real_key():
    env = run_env(BOT.models["router"], BOT.gateway, PROCESS)
    assert env["ANTHROPIC_BASE_URL"] == "https://r"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "r"
    assert env["ANTHROPIC_API_KEY"] == "" and env["CLAUDE_CODE_OAUTH_TOKEN"] == ""
    assert all(env[v] == "claude-sonnet-5" for v in ALIAS_VARS)


def test_run_env_gateway_uses_gateway_key_only():
    env = run_env(BOT.models["gpt"], BOT.gateway, PROCESS)
    assert env["ANTHROPIC_BASE_URL"] == "http://gw:4000"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "g"
    assert env["ANTHROPIC_API_KEY"] == "" and env["CLAUDE_CODE_OAUTH_TOKEN"] == ""
    assert "o" not in env.values()  # the upstream OpenAI key never reaches the bot's runs
    assert all(env[v] == "gpt" for v in ALIAS_VARS)


def test_mcp_config_http_and_stdio():
    assert mcp_config(BOT.mcp_servers["docs"]) == {
        "type": "http",
        "url": "https://docs",
        "headers": {"Authorization": "Bearer r"},
    }
    stdio = mcp_config(BOT.mcp_servers["k8s"])
    assert stdio["command"] == sys.executable
    assert stdio["args"][:2] == ["-m", "matrix_claude_bot.mcp_launch"]
    assert stdio["args"][-3:] == ["npx", "-y", "kube"]
    assert "--keep" in stdio["args"] and "KUBE_TOKEN" in stdio["args"]
    assert stdio["env"] == {"KUBE_TOKEN": "r"}
    assert "r" not in stdio["args"]  # secret values only via env, not argv


def test_launch_parse_and_filter():
    home, keep, cmd = parse(["--home", "/tmp/h", "--keep", "A", "--", "prog", "x"])
    assert (home, keep, cmd) == ("/tmp/h", ["A"], ["prog", "x"])
    env = filtered_env({"A": "1", "B": "2", "PATH": "/p", "ANTHROPIC_API_KEY": "k"}, ["A"], "/h")
    assert env == {"A": "1", "PATH": "/p", "HOME": "/h"}


def test_stdio_mcp_cannot_see_model_credentials(tmp_path):
    script = tmp_path / "fake_mcp.py"
    script.write_text("import json, os; print(json.dumps(dict(os.environ)))")
    cfg = mcp_config(
        parse_bot_config(
            {
                **BOT_YAML,
                "mcp_servers": {
                    **BOT_YAML["mcp_servers"],
                    "fake": {
                        "type": "stdio",
                        "command": sys.executable,
                        "args": [str(script)],
                        "env": {"ALLOWED": {"secret": "RT"}},
                        "tools": ["*"],
                    },
                },
            },
            ENV,
        ).mcp_servers["fake"]
    )
    # Simulate the CLI: its own env (with credentials) merged with the server's env.
    cli_env = {
        "PATH": "/usr/bin:/bin",
        "ANTHROPIC_API_KEY": "sk-ant-real",
        "CLAUDE_CODE_OAUTH_TOKEN": "oauth",
        **cfg["env"],
    }
    out = subprocess.run(
        [cfg["command"], *cfg["args"]],
        env=cli_env,
        capture_output=True,
        text=True,
        cwd=Path(__file__).parents[2],
        check=True,
    ).stdout
    seen = json.loads(out)
    assert "ANTHROPIC_API_KEY" not in seen and "CLAUDE_CODE_OAUTH_TOKEN" not in seen
    assert seen["ALLOWED"] == "r"


def test_fence_allows_only_allowlisted_mcp_tools(tmp_path):
    state = State(":memory:")
    s = profiles.resolve(BOT, state, "!ops:x", thread_key("!ops:x", "$t"), review=False)
    allowed = mcp_tool_allowed(s)
    assert allowed("mcp__docs__search") and allowed("mcp__k8s__anything")
    assert not allowed("mcp__docs__delete") and not allowed("mcp__linear__x")
    assert path_allowed("mcp__docs__search", {}, tmp_path, extra=allowed)
    assert not path_allowed("mcp__docs__delete", {}, tmp_path, extra=allowed)


@pytest.fixture
def ops_options(tmp_path):
    def build(review=False, model=None):
        state = State(":memory:")
        key = thread_key("!ops:x", "$t")
        if model:
            state.set_thread_model(key, model)
        s = profiles.resolve(BOT, state, "!ops:x", key, review=review)
        cfg = Config("http://hs", "@bot:x", "bot", "@admin:x", work_dir=tmp_path)
        req = AgentRequest("k", "hi", None, False, tmp_path, review=review, settings=s)
        return ClaudeRunner(cfg, BOT).build_options(req, [], [])

    return build


def test_build_options_from_settings(ops_options):
    opts = ops_options()
    assert opts.model == "claude-sonnet-5"
    assert opts.env["ANTHROPIC_BASE_URL"] == ""
    assert set(opts.mcp_servers) == {"k8s", "docs"}  # matrix builtin needs the App (T4)
    assert "Agent" in opts.tools
    agents = opts.agents
    assert agents["k8s-expert"].tools == ["Read", "mcp__k8s__*"]
    assert (
        agents["fast"].tools == ["Read", "WebFetch"] and agents["fast"].model == "claude-sonnet-5"
    )
    assert agents["gw"].model == "inherit"  # different endpoint than the run


def test_build_options_gateway_model(ops_options):
    opts = ops_options(model="gpt")
    assert opts.model == "gpt"
    assert opts.env["ANTHROPIC_BASE_URL"] == "http://gw:4000"
    assert opts.env["ANTHROPIC_API_KEY"] == ""


def test_build_options_review_strips(ops_options):
    opts = ops_options(review=True)
    assert set(opts.mcp_servers) == {"docs", "review"}
    assert set(opts.agents) == {"reader", "fast", "gw"}
    assert opts.agents["fast"].tools == ["Read"]  # no web tools in review threads


async def test_subagent_tool_fence(ops_options, tmp_path):
    from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

    opts = ops_options()
    assert isinstance(await opts.can_use_tool("Agent", {}, None), PermissionResultAllow)
    assert isinstance(await opts.can_use_tool("mcp__docs__delete", {}, None), PermissionResultDeny)


def test_fence_blocks_create_thread_in_review():
    state = State(":memory:")
    key = thread_key("!ops:x", "$t")
    normal = mcp_tool_allowed(profiles.resolve(BOT, state, "!ops:x", key, review=False))
    review = mcp_tool_allowed(profiles.resolve(BOT, state, "!ops:x", key, review=True))
    assert normal("mcp__matrix__create_thread")
    assert not review("mcp__matrix__create_thread")
    assert review("mcp__matrix__search_messages")
