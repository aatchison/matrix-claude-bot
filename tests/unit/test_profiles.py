import pytest

from matrix_claude_bot import profiles
from matrix_claude_bot.access import Access
from matrix_claude_bot.botconfig import parse_bot_config
from matrix_claude_bot.config import Config
from matrix_claude_bot.events import Message, Reply
from matrix_claude_bot.router import Router
from matrix_claude_bot.state import State, thread_key

ENV = {"GW": "g", "OAI": "o", "RT": "r"}
BOT_YAML = {
    "gateway": {"url": "http://gw:4000", "key": {"secret": "GW"}},
    "models": {
        "opus": {"type": "anthropic", "model": "claude-opus-5-5"},
        "sonnet": {"type": "anthropic", "model": "claude-sonnet-5"},
        "router": {
            "type": "anthropic",
            "model": "claude-sonnet-5",
            "base_url": "https://r",
            "auth_token": {"secret": "RT"},
        },
        "gpt": {
            "type": "openai",
            "model": "gpt-5",
            "base_url": "https://api.openai.com/v1",
            "api_key": {"secret": "OAI"},
        },
    },
    "mcp_servers": {
        "matrix": {"type": "builtin"},
        "k8s": {"type": "stdio", "command": "npx", "tools": ["*"]},
        "docs": {
            "type": "http",
            "url": "https://docs",
            "tools": ["search"],
            "allow_in_reviews": True,
        },
    },
    "subagents": {
        "k8s-expert": {"description": "d", "prompt": "p", "tools": ["Read", "mcp__k8s__*"]},
        "reader": {"description": "d", "prompt": "p", "tools": ["Read", "Grep"]},
    },
    "profiles": {
        "default": {"models": ["opus", "sonnet"], "mcp": ["matrix"]},
        "ops": {
            "models": ["opus", "sonnet", "router", "gpt"],
            "default_model": "sonnet",
            "mcp": ["matrix", "k8s", "docs"],
            "subagents": ["k8s-expert", "reader"],
        },
    },
    "rooms": {"!ops:x": "ops"},
}
BOT = parse_bot_config(BOT_YAML, ENV)
SU, ROOM, OPS = "@admin:x", "!room:x", "!ops:x"
CFG = Config("http://hs", "@bot:x", "Talos", SU)


@pytest.fixture
def state():
    s = State(":memory:")
    s.allow("room", ROOM)
    s.allow("room", OPS)
    return s


@pytest.fixture
def router(state):
    return Router(CFG, state, Access(state, SU), clock=lambda: 1000.0, bot=BOT)


_n = iter(range(10**6))


def msg(body, room=ROOM, thread="$t", sender="@alice:x", ver=False):
    return Message(room, f"$m{next(_n)}", sender, body, thread, (), True, ver)


def reply_text(router, ev):
    [action] = router.handle(ev)
    assert isinstance(action, Reply)
    return action.text


def test_resolution_precedence(state):
    key = thread_key(OPS, "$t")
    s = profiles.resolve(BOT, state, OPS, key, review=False)
    assert s.profile.name == "ops" and s.model.name == "sonnet"
    state.set_room_model(OPS, "opus")
    assert profiles.resolve(BOT, state, OPS, key, False).model.name == "opus"
    state.set_thread_model(key, "gpt")
    assert profiles.resolve(BOT, state, OPS, key, False).model.name == "gpt"
    state.set_room_profile(OPS, "default")
    s = profiles.resolve(BOT, state, OPS, key, False)
    assert s.profile.name == "default" and s.model.name == "opus"
    assert s.stale_model == "gpt"


def test_review_strips_servers_and_dependent_subagents(state):
    s = profiles.resolve(BOT, state, OPS, thread_key(OPS, "$t"), review=True)
    assert [m.name for m in s.mcp] == ["matrix", "docs"]
    assert [a.name for a in s.subagents] == ["reader"]
    full = profiles.resolve(BOT, state, OPS, thread_key(OPS, "$t"), review=False)
    assert [m.name for m in full.mcp] == ["matrix", "k8s", "docs"]


def test_endpoint_key():
    m = BOT.models
    assert profiles.endpoint_key(m["opus"]) == profiles.endpoint_key(m["sonnet"])
    assert profiles.endpoint_key(m["opus"]) == profiles.endpoint_key(None)
    assert profiles.endpoint_key(m["router"]) != profiles.endpoint_key(m["opus"])
    assert profiles.endpoint_key(m["gpt"]) == ("gateway", "")


def test_model_list(router):
    text = reply_text(router, msg("Talos model", room=OPS))
    assert "`sonnet`: claude-sonnet-5 ← current" in text
    assert "`gpt`: gpt-5 (via gateway" in text


def test_model_switch_same_endpoint_keeps_session(router, state):
    key = thread_key(OPS, "$t")
    state.set_session(key, "s1")
    text = reply_text(router, msg("Talos model opus", room=OPS))
    assert "Switched this thread to `opus`" in text and "fresh session" not in text
    assert state.thread_model(key) == "opus" and state.get_session(key) == "s1"


def test_model_switch_across_endpoints_resets(router, state):
    key = thread_key(OPS, "$t")
    state.set_session(key, "s1")
    state.set_seen(key, "$old")
    text = reply_text(router, msg("Talos model gpt", room=OPS))
    assert "fresh session" in text and "via gateway" in text
    assert state.get_session(key) is None and state.get_seen(key) is None


def test_model_not_in_profile(router, state):
    text = reply_text(router, msg("Talos model gpt"))
    assert "isn't available in this room" in text
    assert state.thread_model(thread_key(ROOM, "$t")) is None


def test_default_config_model_list(state):
    r = Router(CFG, state, Access(state, SU))
    assert "Claude Code's default model" in reply_text(r, msg("Talos model"))


def su(body, room=ROOM):
    return msg(body, room=room, sender=SU, ver=True)


def test_profile_commands_superuser(router, state):
    assert "uses profile `default`" in reply_text(router, su("!profile"))
    assert "now uses profile `ops`" in reply_text(router, su("!profile ops"))
    assert state.room_profile(ROOM) == "ops"
    assert "Unknown profile" in reply_text(router, su("!profile nope"))


def test_room_model_command(router, state):
    assert "isn't in profile" in reply_text(router, su("!model gpt"))
    assert "now `sonnet`" in reply_text(router, su("!model sonnet"))
    assert state.room_model(ROOM) == "sonnet"
    assert "`sonnet`" in reply_text(router, su("!model"))


def test_switching_profile_drops_incompatible_room_model(router, state):
    state.set_room_profile(ROOM, "ops")
    state.set_room_model(ROOM, "gpt")
    reply_text(router, su("!profile default"))
    assert state.room_model(ROOM) is None


@pytest.mark.parametrize(
    "event",
    [
        msg("!profile ops", sender="@mallory:x", ver=True),
        msg("!profile ops", sender=SU, ver=False),
    ],
)
def test_profile_needs_trusted_superuser(router, state, event):
    router.handle(event)
    assert state.room_profile(ROOM) is None
