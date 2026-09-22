import pytest

from matrix_claude_bot.commands import (
    USAGE,
    Command,
    CommandError,
    execute_command,
    parse_command,
)
from matrix_claude_bot.state import Proposal, State

SU = "@admin:x"


@pytest.fixture
def state():
    return State(":memory:")


def run(cmd, state, room="!here:x", now=100.0, thread="$t"):
    return execute_command(
        cmd, state=state, room_id=room, thread_root=thread, superuser=SU, now=now, ttl_s=60
    )


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("hello", None),
        ("!allowlist", Command("allowlist")),
        ("!proposals", Command("proposals")),
        ("!allow user @bob:x", Command("allow", "user", "@bob:x")),
        ("!ALLOW USER @bob:x", Command("allow", "user", "@bob:x")),
        ("!deny room !r:x", Command("deny", "room", "!r:x")),
        ("!allow room here", Command("allow", "room", "here")),
        ("!confirm", Command("confirm")),
        ("!cancel", Command("cancel")),
    ],
)
def test_parse(body, expected):
    assert parse_command(body) == expected


@pytest.mark.parametrize(
    "body",
    [
        "!allow",
        "!confirm now",
        "!allow user bob",
        "!allow room @bob:x",
        "!nope",
        "!allow user @a:x extra",
        "!",
    ],
)
def test_parse_malformed(body):
    with pytest.raises(CommandError, match="Usage"):
        parse_command(body)


def test_allow_and_deny(state):
    assert "Allowed user @bob:x" in run(Command("allow", "user", "@bob:x"), state)
    assert "already allowed" in run(Command("allow", "user", "@bob:x"), state)
    assert state.is_allowed("user", "@bob:x")
    assert "Removed" in run(Command("deny", "user", "@bob:x"), state)
    assert "not on the allowlist" in run(Command("deny", "user", "@bob:x"), state)


def test_here_resolves_to_current_room(state):
    run(Command("allow", "room", "here"), state, room="!cur:x")
    assert state.is_allowed("room", "!cur:x")


def test_superuser_cannot_be_denied(state):
    assert "can't be denied" in run(Command("deny", "user", SU), state)


def test_allowlist_output(state):
    assert run(Command("allowlist"), state) == f"Superuser: {SU}\nUsers: (none)\nRooms: (none)"
    state.allow("user", "@bob:x")
    state.allow("room", "!r:x")
    assert run(Command("allowlist"), state) == f"Superuser: {SU}\nUsers: @bob:x\nRooms: !r:x"


def test_proposals_listing(state):
    assert run(Command("proposals"), state) == "No pending proposals."
    state.add_proposal(Proposal("$old", "!r:x", "$t", "allow", "user", "@old:x", 0.0))
    state.add_proposal(Proposal("$new", "!r:x", "$t", "deny", "room", "!z:x", 90.0))
    out = run(Command("proposals"), state)
    assert "`!deny room !z:x`" in out
    assert "@old:x" not in out


def test_usage_mentions_all_commands():
    for word in ("!allow", "!deny", "!allowlist", "!proposals", "!confirm", "!cancel", "here"):
        assert word in USAGE


def test_confirm_applies_every_pending_proposal_in_thread(state):
    state.add_proposal(Proposal("$a", "!here:x", "$t", "allow", "user", "@a:x", 90.0))
    state.add_proposal(Proposal("$b", "!here:x", "$t", "allow", "room", "!z:x", 95.0))
    state.add_proposal(Proposal("$c", "!here:x", "$other", "allow", "user", "@c:x", 95.0))
    out = run(Command("confirm"), state)
    assert out.count("Allowed") == 2
    assert state.is_allowed("user", "@a:x") and state.is_allowed("room", "!z:x")
    assert not state.is_allowed("user", "@c:x")
