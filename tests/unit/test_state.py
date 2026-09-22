import pytest

from matrix_claude_bot.state import Proposal, State, thread_key


@pytest.fixture
def state():
    s = State(":memory:")
    yield s
    s.close()


def test_allowlist_add_remove(state):
    assert state.allow("user", "@a:x") is True
    assert state.allow("user", "@a:x") is False
    assert state.is_allowed("user", "@a:x")
    assert not state.is_allowed("room", "@a:x")
    assert state.deny("user", "@a:x") is True
    assert state.deny("user", "@a:x") is False
    assert not state.is_allowed("user", "@a:x")


def test_allowlist_listing_sorted(state):
    state.allow("user", "@b:x")
    state.allow("user", "@a:x")
    state.allow("room", "!r:x")
    assert state.allowlist() == {"user": ["@a:x", "@b:x"], "room": ["!r:x"]}


def test_persists_across_reopen(tmp_path):
    path = tmp_path / "state.db"
    s = State(path)
    s.allow("room", "!r:x")
    s.set_session("k", "sess")
    s.close()
    s = State(path)
    assert s.is_allowed("room", "!r:x")
    assert s.get_session("k") == "sess"
    s.close()


def test_sessions(state):
    assert state.get_session("k") is None
    state.set_session("k", "one")
    state.set_session("k", "two")
    assert state.get_session("k") == "two"


def test_follows(state):
    key = thread_key("!r:x", "$root")
    assert key == "!r:x|$root"
    assert not state.is_followed(key)
    state.follow(key)
    state.follow(key)
    assert state.is_followed(key)
    assert state.unfollow(key) is True
    assert state.unfollow(key) is False


def _proposal(event_id="$p", created_at=1000.0):
    return Proposal(event_id, "!r:x", "$root", "allow", "user", "@bob:x", created_at)


def test_take_proposal_once(state):
    state.add_proposal(_proposal())
    assert state.take_proposal("$p", now=1001, ttl_s=60) == _proposal()
    assert state.take_proposal("$p", now=1001, ttl_s=60) is None


def test_expired_proposal_is_dropped(state):
    state.add_proposal(_proposal())
    assert state.take_proposal("$p", now=2000, ttl_s=60) is None
    assert state.pending_proposals(now=1001, ttl_s=60) == []


def test_pending_proposals_excludes_expired(state):
    state.add_proposal(_proposal("$old", 0.0))
    state.add_proposal(_proposal("$new", 1000.0))
    assert [p.event_id for p in state.pending_proposals(now=1010, ttl_s=60)] == ["$new"]


def test_mark_processed(state):
    assert state.mark_processed("$e") is True
    assert state.mark_processed("$e") is False


def test_reviews(state):
    key = thread_key("!r:x", "$root")
    assert not state.is_review_thread(key)
    state.start_review(key, "!r:x", "$root", "acme", "w", 7, "sha1", "/w/pr-7")
    row = state.get_review(key)
    assert (row.owner, row.repo, row.number, row.head_sha, row.draft_json) == (
        "acme",
        "w",
        7,
        "sha1",
        None,
    )
    assert state.pending_draft(key, now=10, ttl_s=60) is None
    state.set_draft(key, "{}", now=10)
    assert state.pending_draft(key, now=20, ttl_s=60).draft_json == "{}"
    assert state.pending_draft(key, now=100, ttl_s=60) is None
    assert state.clear_draft(key) is True
    assert state.clear_draft(key) is False
    assert state.is_review_thread(key)
    state.start_review(key, "!r:x", "$root", "acme", "w", 7, "sha2", "/w/pr-7")
    assert state.get_review(key).head_sha == "sha2"
