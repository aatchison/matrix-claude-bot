import asyncio

import pytest

from matrix_claude_bot.access import Access
from matrix_claude_bot.agent import AgentResult, Dispatcher, EchoRunner, ProposedChange
from matrix_claude_bot.app import App, proposal_text
from matrix_claude_bot.config import Config
from matrix_claude_bot.events import HistoryItem, Invite, Message
from matrix_claude_bot.router import Router
from matrix_claude_bot.state import State, thread_key

BOT, SU, ROOM = "@bot:x", "@admin:x", "!room:x"


class FakeChat:
    user_id = BOT

    def __init__(self, history=None):
        self.sent: list[tuple[str, str, str]] = []
        self.joined: list[str] = []
        self.rejected: list[str] = []
        self.typing: list[bool] = []
        self.history = history or []
        self.extra: dict = {}

    async def send_reply(self, room_id, thread_root, text):
        self.sent.append((room_id, thread_root, text))
        return f"$sent{len(self.sent)}"

    async def set_typing(self, room_id, on):
        self.typing.append(on)

    async def join(self, room_id):
        self.joined.append(room_id)

    async def reject(self, room_id):
        self.rejected.append(room_id)

    async def thread_history(self, room_id, root, limit=100):
        return list(self.history)

    async def get_message(self, room_id, event_id):
        return next((h for h in self.history if h.event_id == event_id), self.extra.get(event_id))


class RecordingRunner(EchoRunner):
    def __init__(self):
        self.requests = []

    async def run(self, req):
        self.requests.append(req)
        return await super().run(req)


_n = iter(range(10**6))


def msg(body, sender="@alice:x", thread=None, ver=False):
    return Message(ROOM, f"$m{next(_n)}", sender, body, thread, (), True, ver)


@pytest.fixture
def setup(tmp_path):
    def make(runner=None, history=None):
        cfg = Config("http://hs", BOT, "bot", SU, data_dir=tmp_path, work_dir=tmp_path / "w")
        state = State(":memory:")
        state.allow("room", ROOM)
        runner = runner or RecordingRunner()
        chat = FakeChat(history)
        app = App(
            cfg,
            state,
            Router(cfg, state, Access(state, SU), clock=lambda: 50.0),
            Dispatcher(runner, max_concurrent=2, timeout_s=5),
            chat,
            clock=lambda: 50.0,
        )
        return app, state, chat, runner

    return make


async def send(app, ev):
    await app.on_event(ev)
    await app.drain()


async def test_mention_gets_threaded_reply(setup):
    app, state, chat, runner = setup()
    ev = msg("@bot:x hello")
    await send(app, ev)
    assert chat.sent == [(ROOM, ev.event_id, "echo: [@alice:x] @bot:x hello")]
    assert state.get_session(thread_key(ROOM, ev.event_id)).startswith("echo-")
    assert chat.typing[0] is True and chat.typing[-1] is False


async def test_follow_up_resumes_session(setup):
    app, state, chat, runner = setup()
    first = msg("@bot:x one")
    await send(app, first)
    await send(app, msg("@bot:x two", thread=first.event_id))
    assert runner.requests[1].resume == state.get_session(thread_key(ROOM, first.event_id))
    assert runner.requests[0].workdir == runner.requests[1].workdir


async def test_no_reply_is_suppressed(setup):
    app, state, chat, _ = setup()
    await send(app, msg("@bot:x shh"))
    assert chat.sent == []


async def test_error_is_reported(setup):
    class Failing:
        async def run(self, req):
            return AgentResult(None, None, error="timeout")

    app, state, chat, _ = setup(runner=Failing())
    await send(app, msg("@bot:x hi"))
    assert chat.sent[0][2] == "⚠️ run failed: timeout"


def h(event_id, sender, body):
    return HistoryItem(event_id, sender, body)


def tmsg(event_id, body, sender="@alice:x", thread="$root", reply_to=None):
    return Message(ROOM, event_id, sender, body, thread, (), True, False, reply_to)


async def test_first_mention_in_thread_gets_whole_thread(setup):
    history = [
        h("$root", "@alice:x", "compose or kubernetes?"),
        h("$1", "@bob:x", "kubernetes is better"),
        h("$2", "@alice:x", "@bot:x what's the difference?"),
    ]
    app, state, chat, runner = setup(history=history)
    await send(app, tmsg("$2", "@bot:x what's the difference?"))
    prompt = runner.requests[0].prompt
    assert "[@alice:x] compose or kubernetes?\n[@bob:x] kubernetes is better" in prompt
    assert prompt.count("what's the difference") == 1
    assert prompt.endswith("Message for you:\n[@alice:x] @bot:x what's the difference?")
    assert state.get_seen(thread_key(ROOM, "$root")) == "$2"


async def test_later_mention_gets_only_unseen_and_skips_bot(setup):
    history = [
        h("$root", "@alice:x", "q"),
        h("$1", "@alice:x", "@bot:x first"),
        h("$b1", BOT, "bot answer"),
        h("$2", "@bob:x", "side comment"),
        h("$3", "@alice:x", "@bot:x again"),
    ]
    app, state, chat, runner = setup(history=history)
    state.set_seen(thread_key(ROOM, "$root"), "$1")
    await send(app, tmsg("$3", "@bot:x again"))
    prompt = runner.requests[0].prompt
    assert "[@bob:x] side comment" in prompt
    assert "[@alice:x] q" not in prompt and "@bot:x first" not in prompt
    assert "bot answer" not in prompt


async def test_top_level_mention_has_no_history(setup):
    app, state, chat, runner = setup(history=[h("$x", "@bob:x", "unrelated")])
    await send(app, msg("@bot:x hi"))
    assert runner.requests[0].prompt == "[@alice:x] @bot:x hi"


async def test_reply_includes_replied_to_message(setup):
    app, state, chat, runner = setup()
    chat.extra["$q"] = h("$q", "@bob:x", "docker-compose is fine, but kubernetes is better")
    await send(app, Message(ROOM, "$m-r", "@alice:x", "bot:", None, (), True, False, "$q"))
    prompt = runner.requests[0].prompt
    assert "reply to:\n[@bob:x] docker-compose is fine, but kubernetes is better" in prompt


async def test_reply_target_already_in_unseen_is_not_duplicated(setup):
    history = [h("$root", "@a:x", "r"), h("$q", "@bob:x", "k8s?"), h("$2", "@alice:x", "bot:")]
    app, state, chat, runner = setup(history=history)
    await send(app, tmsg("$2", "bot:", reply_to="$q"))
    assert runner.requests[0].prompt.count("k8s?") == 1


async def test_join_follows_and_reads_thread(setup):
    history = [
        h("$root", "@alice:x", "root question"),
        h("$1", "@bob:x", "an answer"),
        h("$2", "@alice:x", "@bot:x join"),
    ]
    app, state, chat, runner = setup(history=history)
    await send(app, tmsg("$2", "@bot:x join"))
    prompt = runner.requests[0].prompt
    assert "[@alice:x] root question\n[@bob:x] an answer" in prompt
    assert prompt.count("@bot:x join") == 1
    assert state.is_followed(thread_key(ROOM, "$root"))


async def test_superuser_proposal_is_posted_and_confirmable(setup):
    app, state, chat, _ = setup()
    ev = msg("@bot:x please propose allow user @dave:x", sender=SU, ver=True)
    await send(app, ev)
    posted = [s for s in chat.sent if s[2].startswith("Proposed:")]
    assert posted == [(ROOM, ev.event_id, proposal_text("allow", "user", "@dave:x"))]
    assert not state.is_allowed("user", "@dave:x")
    await send(app, msg("!confirm", sender=SU, thread=ev.event_id, ver=True))
    assert state.is_allowed("user", "@dave:x")
    assert "Allowed user @dave:x" in chat.sent[-1][2]


async def test_non_superuser_proposals_are_dropped(setup):
    class Sneaky:
        async def run(self, req):
            return AgentResult("ok", "s", proposals=[ProposedChange("allow", "user", "@m:x")])

    app, state, chat, _ = setup(runner=Sneaky())
    await send(app, msg("@bot:x hi"))
    assert not any(s[2].startswith("Proposed:") for s in chat.sent)


async def test_invite_actions(setup):
    app, state, chat, _ = setup()
    await send(app, Invite("!new:x", SU))
    await send(app, Invite("!bad:x", "@stranger:x"))
    assert chat.joined == ["!new:x"]
    assert chat.rejected == ["!bad:x"]


async def test_runs_in_different_threads_overlap(setup):
    class Slow:
        running = 0
        peak = 0

        async def run(self, req):
            Slow.running += 1
            Slow.peak = max(Slow.peak, Slow.running)
            await asyncio.sleep(0.05)
            Slow.running -= 1
            return AgentResult("ok", "s")

    app, *_ = setup(runner=Slow())
    await app.on_event(msg("@bot:x a"))
    await app.on_event(msg("@bot:x b"))
    await app.drain()
    assert Slow.peak == 2


async def test_router_exception_does_not_propagate(setup, monkeypatch):
    app, *_ = setup()

    def boom(ev):
        raise RuntimeError("bad event")

    monkeypatch.setattr(app._router, "handle", boom)
    await app.on_event(msg("@bot:x hi"))


async def test_drain_timeout_cancels_stuck_runs(setup):
    class Stuck:
        async def run(self, req):
            await asyncio.sleep(60)

    app, *_ = setup(runner=Stuck())
    await app.on_event(msg("@bot:x hi"))
    await asyncio.wait_for(app.drain(0.05), timeout=2)


async def test_endpoint_change_via_room_default_resets_session(tmp_path):
    from matrix_claude_bot.botconfig import parse_bot_config

    bot = parse_bot_config(
        {
            "models": {
                "opus": {"type": "anthropic", "model": "claude-opus-5-5"},
                "router": {"type": "anthropic", "model": "m", "base_url": "https://r"},
            },
            "profiles": {"default": {"models": ["opus", "router"]}},
        },
        {},
    )
    cfg = Config("http://hs", BOT, "bot", SU, data_dir=tmp_path, work_dir=tmp_path / "w")
    state = State(":memory:")
    state.allow("room", ROOM)
    runner = RecordingRunner()
    chat = FakeChat()
    app = App(
        cfg,
        state,
        Router(cfg, state, Access(state, SU), bot=bot),
        Dispatcher(runner, max_concurrent=1, timeout_s=5),
        chat,
        bot=bot,
    )
    first = msg("@bot:x hi")
    await send(app, first)
    key = thread_key(ROOM, first.event_id)
    assert state.get_session(key) is not None
    state.set_room_model(ROOM, "router")  # what !model router does: no thread override
    await send(app, msg("@bot:x again", thread=first.event_id))
    assert runner.requests[-1].resume is None  # fresh session on the new endpoint
    assert runner.requests[-1].settings.model.name == "router"
