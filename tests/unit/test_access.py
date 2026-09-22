import pytest

from matrix_claude_bot.access import Access
from matrix_claude_bot.state import State

SU = "@admin:x"


@pytest.fixture
def state():
    return State(":memory:")


@pytest.fixture
def access(state):
    return Access(state, SU)


@pytest.mark.parametrize(
    ("user", "encrypted", "verified", "expected"),
    [
        (SU, True, True, True),
        (SU, False, True, False),
        (SU, True, False, False),
        ("@mallory:x", True, True, False),
    ],
)
def test_trusted_superuser(access, user, encrypted, verified, expected):
    assert access.is_trusted_superuser(user, encrypted=encrypted, verified=verified) is expected


def test_invites(access, state):
    assert access.can_invite(SU, "!r:x")
    assert not access.can_invite("@bob:x", "!r:x")
    state.allow("user", "@bob:x")
    assert access.can_invite("@bob:x", "!r:x")
    assert access.can_invite("@carol:x", "!allowed:x") is False
    state.allow("room", "!allowed:x")
    assert access.can_invite("@carol:x", "!allowed:x")


def test_may_use(access, state):
    assert not access.may_use("!r:x", "@bob:x")
    assert access.may_use("!r:x", SU)
    state.allow("room", "!r:x")
    assert access.may_use("!r:x", "@bob:x")
    state.allow("user", "@carol:x")
    assert access.may_use("!other:x", "@carol:x")
