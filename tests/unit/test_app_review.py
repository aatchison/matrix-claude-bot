import pytest
from aiohttp.test_utils import TestServer

from matrix_claude_bot.access import Access
from matrix_claude_bot.agent import AgentResult, Dispatcher, EchoRunner
from matrix_claude_bot.app import App
from matrix_claude_bot.config import Config
from matrix_claude_bot.events import Message
from matrix_claude_bot.github import GitHubClient
from matrix_claude_bot.router import Router
from matrix_claude_bot.state import State, thread_key
from tests.fakegithub import FakeGitHub, FakePR, generate_key
from tests.gitrepo import make_pr_repo, push_new_head
from tests.unit.test_app import FakeChat

BOT, SU, ROOM = "@bot:x", "@admin:x", "!room:x"
PRIVATE, PUBLIC = generate_key()
_n = iter(range(10**6))


def msg(body, sender="@alice:x", thread=None, ver=False):
    return Message(ROOM, f"$m{next(_n)}", sender, body, thread, (), True, ver)


class Recording(EchoRunner):
    def __init__(self):
        self.requests = []

    async def run(self, req):
        self.requests.append(req)
        return await super().run(req)


@pytest.fixture
async def env(tmp_path):
    remote = tmp_path / "remote"
    head, diff = make_pr_repo(remote, "acme", "widgets", 7)
    gh = FakeGitHub(42, PUBLIC, installed={"acme/widgets"})
    gh.prs[("acme/widgets", 7)] = FakePR(7, head, diff)
    server = TestServer(gh.app())
    await server.start_server()
    api = str(server.make_url("")).rstrip("/")
    cfg = Config(
        "http://hs",
        BOT,
        "bot",
        SU,
        data_dir=tmp_path / "d",
        work_dir=tmp_path / "w",
        github_app_id=42,
        github_api=api,
        github_git_base=f"file://{remote}",
    )
    state = State(":memory:")
    state.allow("room", ROOM)
    chat = FakeChat()
    runner = Recording()
    client = GitHubClient(42, PRIVATE, api)
    app = App(
        cfg,
        state,
        Router(cfg, state, Access(state, SU)),
        Dispatcher(runner, max_concurrent=2, timeout_s=5),
        chat,
        github=client,
    )

    class Env:
        pass

    e = Env()
    e.__dict__.update(
        cfg=cfg, state=state, chat=chat, runner=runner, gh=gh, app=app, head=head, remote=remote
    )
    yield e
    await client.close()
    await server.close()


async def send(app, ev):
    await app.on_event(ev)
    await app.drain()


async def start_review(e):
    ev = msg("@bot:x review acme/widgets#7")
    await send(e.app, ev)
    return ev.event_id


async def test_review_posts_draft_with_approve_link(env):
    root = await start_review(env)
    texts = [t for _, r, t in env.chat.sent if r == root]
    assert texts[0] == f"Reviewing acme/widgets#7 at `{env.head[:7]}`…"
    review = texts[1]
    assert review.startswith(f"**Review of acme/widgets#7** at `{env.head[:7]}`")
    assert "- `app.py:6` — echo: last changed line" in review
    assert review.endswith("https://github.com/acme/widgets/pull/7/files")
    [req] = env.runner.requests
    assert req.review is True and "pr-7/DIFF.patch" in req.prompt
    assert env.state.pending_draft(thread_key(ROOM, root), 1e12, 1e13) is not None
    assert env.gh.reviews == []


async def test_confirm_posts_comment_review(env):
    root = await start_review(env)
    await send(env.app, msg("!confirm", sender=SU, thread=root, ver=True))
    [posted] = env.gh.reviews
    assert posted["event"] == "COMMENT" and posted["commit_id"] == env.head
    assert posted["comments"] == [
        {"path": "app.py", "line": 6, "side": "RIGHT", "body": "echo: last changed line"}
    ]
    assert "not an approval" in posted["body"]
    last = env.chat.sent[-1][2]
    assert "Posted the review as a comment" in last and last.endswith("/pull/7/files")
    assert env.state.pending_draft(thread_key(ROOM, root), 1e12, 1e13) is None


async def test_non_superuser_confirm_does_not_post(env):
    root = await start_review(env)
    await send(env.app, msg("!confirm", thread=root, ver=True))
    assert env.gh.reviews == []


async def test_head_moved_refuses(env):
    root = await start_review(env)
    env.gh.prs[("acme/widgets", 7)].head_sha = push_new_head(env.remote, "acme", "widgets", 7)
    await send(env.app, msg("!confirm", sender=SU, thread=root, ver=True))
    assert env.gh.reviews == []
    assert "has new commits since this review" in env.chat.sent[-1][2]


async def test_follow_up_in_review_thread_is_review_mode(env):
    root = await start_review(env)
    await send(env.app, msg("@bot:x why line 6?", thread=root))
    assert env.runner.requests[-1].review is True
    assert env.runner.requests[-1].resume == env.state.get_session(thread_key(ROOM, root))
    assert env.runner.requests[-1].resume is not None


@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        (lambda e: e.gh.installed.clear(), "I don't have access to acme/widgets"),
        (lambda e: e.gh.prs.clear(), "acme/widgets#7 not found."),
        (lambda e: setattr(e.gh.prs[("acme/widgets", 7)], "state", "closed"), "is closed"),
    ],
)
async def test_review_errors(env, setup, expected):
    setup(env)
    await start_review(env)
    assert expected in env.chat.sent[-1][2]
    assert env.runner.requests == []


async def test_diff_too_large(env, tmp_path):
    import dataclasses

    env.app._cfg = dataclasses.replace(env.cfg, review_max_diff_bytes=10)
    await start_review(env)
    assert "too large" in env.chat.sent[-1][2]


async def test_no_draft_posts_text(env):
    class Plain:
        async def run(self, req):
            return AgentResult("I couldn't finish the review.", "s")

    env.app._dispatcher = Dispatcher(Plain(), max_concurrent=1, timeout_s=5)
    root = await start_review(env)
    assert env.chat.sent[-1] == (ROOM, root, "I couldn't finish the review.")
    assert env.state.pending_draft(thread_key(ROOM, root), 1e12, 1e13) is None


async def test_proposals_from_review_runs_are_dropped(env):
    from matrix_claude_bot.agent import ProposedChange

    class Injected(EchoRunner):
        async def run(self, req):
            result = await super().run(req)
            result.proposals = [ProposedChange("allow", "user", "@attacker:x")]
            return result

    env.app._dispatcher = Dispatcher(Injected(), max_concurrent=1, timeout_s=5)
    ev = msg("@bot:x review acme/widgets#7", sender=SU, ver=True)
    await send(env.app, ev)
    assert not any(t.startswith("Proposed:") for _, _, t in env.chat.sent)
    await send(env.app, msg("!confirm", sender=SU, thread=ev.event_id, ver=True))
    assert not env.state.is_allowed("user", "@attacker:x")
    assert len(env.gh.reviews) == 1
