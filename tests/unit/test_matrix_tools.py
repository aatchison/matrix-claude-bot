import pytest

from matrix_claude_bot import matrix_tools as mt
from matrix_claude_bot.botconfig import McpCfg, default_bot_config
from matrix_claude_bot.events import HistoryItem
from matrix_claude_bot.state import State, thread_key

ROOM, ALICE = "!room:x", "@alice:x"


class Chat:
    def __init__(self):
        self.members = {ALICE}
        self.messages = [
            HistoryItem("$root", ALICE, "Should we use kubernetes?"),
            HistoryItem("$a", "@bob:x", "compose is fine for now", "$root"),
            HistoryItem("$b", ALICE, "Kubernetes gives us autoscaling", "$root"),
            HistoryItem("$c", "@bob:x", "lunch?"),
        ]
        self.sent = []

    async def is_member(self, room, user):
        return room == ROOM and user in self.members

    async def get_message(self, room, event_id):
        return next((m for m in self.messages if m.event_id == event_id), None)

    async def thread_history(self, room, root, limit=100):
        return [m for m in self.messages if m.event_id == root or m.thread_root == root]

    async def recent_messages(self, room, limit=500):
        return list(self.messages)

    async def send_message(self, room, text):
        self.sent.append((room, text))
        return f"$new{len(self.sent)}"


@pytest.fixture
def ctx():
    def make(review=False, limiter=None, now=1000.0):
        return mt.MatrixToolContext(
            Chat(),
            State(":memory:"),
            ROOM,
            ALICE,
            review,
            limiter or mt.RateLimiter(),
            clock=lambda: now,
        )

    return make


def text(result):
    return result["content"][0]["text"]


async def test_fetch_thread(ctx):
    c = ctx()
    out = text(await mt.fetch_thread(c, {"event_id": "$root"}))
    assert out.startswith(mt.UNTRUSTED)
    assert "[@bob:x] compose is fine for now  (event $a)" in out
    assert "lunch" not in out


async def test_fetch_thread_rejects_unknown_or_bad_ids(ctx):
    c = ctx()
    assert (await mt.fetch_thread(c, {"event_id": "$nope"}))["is_error"]
    assert (await mt.fetch_thread(c, {"event_id": "!room:x"}))["is_error"]


async def test_search(ctx):
    c = ctx()
    out = text(await mt.search_messages(c, {"query": "KUBERNETES"}))
    assert "(event $root)" in out and "(event $b, in thread $root)" in out
    assert "lunch" not in out
    assert "No matches" in text(await mt.search_messages(c, {"query": "zebra"}))
    assert (await mt.search_messages(c, {"query": " "}))["is_error"]


async def test_membership_is_checked_every_call(ctx):
    c = ctx()
    c.chat.members.clear()
    for fn, args in [
        (mt.fetch_thread, {"event_id": "$root"}),
        (mt.search_messages, {"query": "k"}),
        (mt.create_thread, {"title": "t", "seed": "s"}),
    ]:
        result = await fn(c, args)
        assert result["is_error"] and "no longer in this room" in text(result)
    assert c.chat.sent == []


async def test_create_thread_posts_and_follows(ctx):
    c = ctx()
    out = text(await mt.create_thread(c, {"title": "Blackboard design", "seed": "Summary..."}))
    assert "$new1" in out
    assert c.chat.sent == [(ROOM, "**Blackboard design**\n\nSummary...")]
    assert c.state.is_followed(thread_key(ROOM, "$new1"))


async def test_create_thread_limits(ctx):
    c = ctx()
    await mt.create_thread(c, {"title": "a", "seed": "b"})
    second = await mt.create_thread(c, {"title": "a", "seed": "b"})
    assert second["is_error"] and "one new thread per turn" in text(second).lower()
    limiter = mt.RateLimiter(limit=5, window_s=3600)
    for _ in range(5):
        assert not (await mt.create_thread(ctx(limiter=limiter), {"title": "t", "seed": "s"})).get(
            "is_error"
        )
    blocked = await mt.create_thread(ctx(limiter=limiter), {"title": "t", "seed": "s"})
    assert blocked["is_error"] and "limit" in text(blocked)
    later = ctx(limiter=limiter, now=1000.0 + 3601)
    assert not (await mt.create_thread(later, {"title": "t", "seed": "s"})).get("is_error")


async def test_create_thread_never_in_review(ctx):
    c = ctx(review=True)
    assert (await mt.create_thread(c, {"title": "t", "seed": "s"}))["is_error"]
    server = default_bot_config().mcp_servers["matrix"]
    assert mt.enabled_tools(server, review=True) == ["fetch_thread", "search_messages"]
    assert mt.enabled_tools(server, review=False) == [
        "fetch_thread",
        "search_messages",
        "create_thread",
    ]


def test_allowlist_limits_tools():
    only_search = McpCfg("matrix", "builtin", tools=("search_messages",))
    assert mt.enabled_tools(only_search, review=False) == ["search_messages"]


def test_build_server(ctx):
    server = mt.build_matrix_server(ctx(), default_bot_config().mcp_servers["matrix"])
    assert server["type"] == "sdk" and server["name"] == "matrix"
