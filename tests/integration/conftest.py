"""Fixtures for end-to-end tests against the dev Synapse (docker compose --profile dev)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import os
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import aiohttp
import pytest
from aiohttp.test_utils import TestServer
from nio import (
    AsyncClient,
    InviteMemberEvent,
    LoginResponse,
    MatrixRoom,
    RoomCreateResponse,
    RoomMessageText,
)

from matrix_claude_bot import setup_cli
from matrix_claude_bot.access import Access
from matrix_claude_bot.agent import Dispatcher, EchoRunner
from matrix_claude_bot.app import App
from matrix_claude_bot.botconfig import BotConfig
from matrix_claude_bot.config import Config
from matrix_claude_bot.github import GitHubClient
from matrix_claude_bot.matrix_client import NioChatClient, client_config
from matrix_claude_bot.router import Router
from matrix_claude_bot.state import State
from tests.fakegithub import FakeGitHub, FakePR, generate_key
from tests.gitrepo import make_pr_repo

SYNAPSE_URL = os.environ.get("SYNAPSE_URL", "http://localhost:8008")
SHARED_SECRET = os.environ.get("SYNAPSE_SHARED_SECRET", "dev-only-shared-secret")
TIMEOUT_S = 20
GITHUB_PRIVATE_KEY, GITHUB_PUBLIC_KEY = generate_key()


def pytest_collection_modifyitems(items):
    for item in items:
        item.add_marker(pytest.mark.integration)


async def _synapse_up() -> bool:
    try:
        async with aiohttp.ClientSession() as s, s.get(f"{SYNAPSE_URL}/health") as r:
            return r.status == 200
    except aiohttp.ClientError:
        return False


@pytest.fixture(autouse=True)
async def require_synapse():
    if not await _synapse_up():
        if os.environ.get("CI"):
            pytest.fail(f"Synapse not reachable at {SYNAPSE_URL}")
        pytest.skip(f"Synapse not reachable at {SYNAPSE_URL}")


async def register(localpart: str, password: str) -> str:
    url = f"{SYNAPSE_URL}/_synapse/admin/v1/register"
    async with aiohttp.ClientSession() as s:
        async with s.get(url) as r:
            nonce = (await r.json())["nonce"]
        mac = hmac.new(SHARED_SECRET.encode(), digestmod=hashlib.sha1)
        mac.update(
            b"\x00".join([nonce.encode(), localpart.encode(), password.encode(), b"notadmin"])
        )
        body = {"nonce": nonce, "username": localpart, "password": password, "mac": mac.hexdigest()}
        async with s.post(url, json=body) as r:
            data = await r.json()
            assert r.status == 200, data
            return data["user_id"]


async def wait_for(predicate: Callable[[], object], within: float = TIMEOUT_S, what: str = ""):
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        await asyncio.sleep(0.2)
    raise AssertionError(f"timed out waiting for {what or predicate}")


@dataclass
class Seen:
    room_id: str
    event_id: str
    sender: str
    body: str
    thread_root: str | None


@dataclass
class TestUser:
    """A plain nio client standing in for a human using Element."""

    user_id: str
    client: AsyncClient
    seen: list[Seen] = field(default_factory=list)
    invites: list[str] = field(default_factory=list)
    _task: asyncio.Task | None = None

    @classmethod
    async def create(cls, name: str, store: Path) -> TestUser:
        localpart = f"{name}-{secrets.token_hex(4)}"
        user_id = await register(localpart, "pw")
        os.makedirs(store, exist_ok=True)
        client = AsyncClient(SYNAPSE_URL, user_id, store_path=str(store), config=client_config())
        resp = await client.login("pw", device_name=f"{name}-test")
        assert isinstance(resp, LoginResponse), resp
        await client.keys_upload()
        return cls(user_id, client)

    @property
    def fingerprint(self) -> str:
        return self.client.olm.account.identity_keys["ed25519"]

    def start(self) -> None:
        async def on_text(room: MatrixRoom, ev: RoomMessageText) -> None:
            rel = ev.source["content"].get("m.relates_to") or {}
            root = rel.get("event_id") if rel.get("rel_type") == "m.thread" else None
            self.seen.append(Seen(room.room_id, ev.event_id, ev.sender, ev.body, root))

        async def on_invite(room: MatrixRoom, ev: InviteMemberEvent) -> None:
            if ev.state_key == self.user_id and ev.membership == "invite":
                self.invites.append(room.room_id)

        self.client.add_event_callback(on_text, RoomMessageText)
        self.client.add_event_callback(on_invite, InviteMemberEvent)
        self._task = asyncio.create_task(self.client.sync_forever(timeout=1000, full_state=True))

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        await self.client.close()

    async def create_encrypted_room(self, invite: list[str]) -> str:
        resp = await self.client.room_create(
            invite=invite,
            initial_state=[
                {
                    "type": "m.room.encryption",
                    "state_key": "",
                    "content": {"algorithm": "m.megolm.v1.aes-sha2"},
                }
            ],
        )
        assert isinstance(resp, RoomCreateResponse), resp
        return resp.room_id

    async def wait_member(self, room_id: str, user_id: str) -> None:
        await wait_for(
            lambda: (room := self.client.rooms.get(room_id)) and user_id in room.users,
            what=f"{user_id} to join {room_id}",
        )
        if self.client.should_query_keys:
            await self.client.keys_query()

    async def send(
        self,
        room_id: str,
        body: str,
        thread_root: str | None = None,
        mentions: list[str] | None = None,
    ) -> str:
        content: dict = {"msgtype": "m.text", "body": body}
        if thread_root:
            content["m.relates_to"] = {"rel_type": "m.thread", "event_id": thread_root}
        if mentions is not None:
            content["m.mentions"] = {"user_ids": mentions}
        if self.client.should_query_keys:
            await self.client.keys_query()
        resp = await self.client.room_send(
            room_id, "m.room.message", content, ignore_unverified_devices=True
        )
        return resp.event_id

    async def react(self, room_id: str, event_id: str, key: str) -> None:
        content = {"m.relates_to": {"rel_type": "m.annotation", "event_id": event_id, "key": key}}
        await self.client.room_send(room_id, "m.reaction", content, ignore_unverified_devices=True)

    def replies_from(self, sender: str, room_id: str, thread_root: str | None = None) -> list[Seen]:
        return [
            s
            for s in self.seen
            if s.sender == sender
            and s.room_id == room_id
            and (thread_root is None or s.thread_root == thread_root)
        ]


@dataclass
class Harness:
    bot_id: str
    admin: TestUser
    carol: TestUser
    chat: NioChatClient
    state: State
    app: App

    async def reply(self, user: TestUser, room_id: str, thread_root: str, count: int = 1) -> Seen:
        found = await wait_for(
            lambda: (
                len(user.replies_from(self.bot_id, room_id, thread_root)) >= count
                and user.replies_from(self.bot_id, room_id, thread_root)
            ),
            what=f"bot reply #{count} in thread {thread_root}",
        )
        return found[count - 1]


@dataclass
class GitHubFixture:
    fake: FakeGitHub
    remote: Path
    head: str


@contextlib.asynccontextmanager
async def running_harness(
    tmp_path, monkeypatch, github: GitHubFixture | None = None, bot: BotConfig | None = None
):
    admin = await TestUser.create("admin", tmp_path / "admin")
    carol = await TestUser.create("carol", tmp_path / "carol")

    bot_local = f"bot-{secrets.token_hex(4)}"
    bot_id = await register(bot_local, "botpw")
    data = tmp_path / "bot-data"
    monkeypatch.setattr(setup_cli, "DATA_DIR", data)
    assert await setup_cli.login(SYNAPSE_URL, bot_id, "botpw", "bot-test") == 0
    assert await setup_cli.trust(admin.user_id, admin.client.device_id, admin.fingerprint) == 0

    server = client = None
    gh_kwargs: dict = {}
    if github is not None:
        server = TestServer(github.fake.app())
        await server.start_server()
        api = str(server.make_url("")).rstrip("/")
        gh_kwargs = {
            "github_app_id": github.fake.app_id,
            "github_api": api,
            "github_git_base": f"file://{github.remote}",
        }
        client = GitHubClient(github.fake.app_id, GITHUB_PRIVATE_KEY, api)

    cfg = Config(
        homeserver=SYNAPSE_URL,
        bot_user_id=bot_id,
        bot_display_name=bot_local,
        superuser=admin.user_id,
        data_dir=data,
        work_dir=tmp_path / "work",
        agent="echo",
        **gh_kwargs,
    )
    state = State(cfg.state_path)
    chat = NioChatClient(cfg)
    app = App(
        cfg,
        state,
        Router(cfg, state, Access(state, cfg.superuser), bot=bot),
        Dispatcher(EchoRunner(), max_concurrent=2, timeout_s=10),
        chat,
        github=client,
        bot=bot,
    )
    bot_task = asyncio.create_task(chat.start(app.on_event))
    admin.start()
    carol.start()
    await asyncio.sleep(0.5)
    try:
        yield Harness(bot_id, admin, carol, chat, state, app)
    finally:
        bot_task.cancel()
        await chat.close()
        await admin.stop()
        await carol.stop()
        if client is not None:
            await client.close()
        if server is not None:
            await server.close()
        state.close()


@pytest.fixture
async def harness(tmp_path, monkeypatch):
    async with running_harness(tmp_path, monkeypatch) as h:
        yield h


@pytest.fixture
def github_fixture(tmp_path) -> GitHubFixture:
    remote = tmp_path / "remote"
    head, diff = make_pr_repo(remote, "acme", "widgets", 7)
    fake = FakeGitHub(42, GITHUB_PUBLIC_KEY, installed={"acme/widgets"})
    fake.prs[("acme/widgets", 7)] = FakePR(7, head, diff)
    return GitHubFixture(fake, remote, head)


@pytest.fixture
async def review_harness(tmp_path, monkeypatch, github_fixture):
    async with running_harness(tmp_path, monkeypatch, github_fixture) as h:
        yield h, github_fixture


@pytest.fixture
async def config_harness(tmp_path, monkeypatch):
    from matrix_claude_bot.botconfig import parse_bot_config

    bot = parse_bot_config(
        {
            "models": {
                "opus": {"type": "anthropic", "model": "claude-opus-5-5"},
                "sonnet": {"type": "anthropic", "model": "claude-sonnet-5"},
            },
            "mcp_servers": {"matrix": {"type": "builtin"}},
            "profiles": {
                "default": {"models": ["opus", "sonnet"], "mcp": ["matrix"]},
                "quiet": {"models": ["sonnet"], "mcp": []},
            },
        },
        {},
    )
    async with running_harness(tmp_path, monkeypatch, bot=bot) as h:
        yield h
