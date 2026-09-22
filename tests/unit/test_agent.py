import asyncio
import os
from pathlib import Path

import pytest

from matrix_claude_bot.agent import (
    BUILTIN_TOOLS,
    PROPOSE_TOOL,
    REVIEW_TOOL,
    AgentRequest,
    AgentResult,
    ClaudeRunner,
    Dispatcher,
    EchoRunner,
    ProposedChange,
    normalize_reply,
    parse_proposal,
    path_allowed,
    record_review,
    workdir_for,
)
from matrix_claude_bot.config import Config
from matrix_claude_bot.prompts import NO_REPLY, format_context, format_turn
from matrix_claude_bot.review import ReviewComment, ReviewDraft


@pytest.fixture
def cfg(tmp_path):
    return Config(
        "http://hs", "@bot:x", "bot", "@admin:x", data_dir=tmp_path / "d", work_dir=tmp_path / "w"
    )


def req(key="k", prompt="hi", resume=None, superuser=False, workdir=Path("/tmp")):
    return AgentRequest(key, prompt, resume, superuser, workdir)


# path fence


@pytest.fixture
def wd(tmp_path):
    d = tmp_path / "threads" / "abc"
    d.mkdir(parents=True)
    (d / "notes.txt").write_text("x")
    return d


@pytest.mark.parametrize(
    ("tool", "tool_input", "ok"),
    [
        ("Read", {"file_path": "notes.txt"}, True),
        ("Read", {"file_path": "{wd}/notes.txt"}, True),
        ("Glob", {"pattern": "*.py"}, True),
        ("Grep", {"pattern": "x", "path": "{wd}"}, True),
        ("Read", {"file_path": "/data/credentials.json"}, False),
        ("Read", {"file_path": "../../../../data/credentials.json"}, False),
        ("Glob", {"pattern": "*", "path": "/home/bot/.claude"}, False),
        ("Glob", {"pattern": "/data/**/*"}, False),
        ("Glob", {"pattern": "../../../../data/*"}, False),
        ("Glob", {"pattern": "sub/../../x"}, False),
        ("Glob", {"pattern": "~/.claude/*"}, False),
        ("Glob", {"pattern": "**/*.md"}, True),
        ("Grep", {"pattern": "\\.\\./etc", "glob": "*.py"}, True),
        ("Grep", {"pattern": "x", "glob": "../../*"}, False),
        ("Grep", {"pattern": "x", "glob": "/data/*"}, False),
        ("Grep", {"pattern": "x", "path": "{wd}/../other"}, False),
        ("Read", {"file_path": 42}, False),
        ("WebFetch", {"url": "https://example.org"}, True),
        ("WebSearch", {"query": "x"}, True),
        (PROPOSE_TOOL, {}, True),
        ("Bash", {"command": "cat /data/credentials.json"}, False),
        ("Write", {"file_path": "notes.txt", "content": ""}, False),
        ("Edit", {"file_path": "notes.txt"}, False),
        ("mcp__other__thing", {}, False),
    ],
)
def test_path_allowed(wd, tool, tool_input, ok):
    tool_input = {k: v.format(wd=wd) if isinstance(v, str) else v for k, v in tool_input.items()}
    assert path_allowed(tool, tool_input, wd) is ok


def test_symlink_escape_denied(wd, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("s")
    os.symlink(secret, wd / "link.txt")
    assert path_allowed("Read", {"file_path": "link.txt"}, wd) is False


def test_workdir_for_is_stable_and_created(cfg):
    a = workdir_for(cfg, "!r:x|$root")
    assert a == workdir_for(cfg, "!r:x|$root")
    assert a != workdir_for(cfg, "!r:x|$other")
    assert a.is_dir() and a.parent == cfg.work_dir / "threads"


# replies, prompts, proposals


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (None, None),
        ("", None),
        ("  ", None),
        (NO_REPLY, None),
        (f"  {NO_REPLY}\n", None),
        (" hello ", "hello"),
    ],
)
def test_normalize_reply(text, expected):
    assert normalize_reply(text) == expected


def test_format_context():
    current = format_turn("@a:x", "bot: thoughts?")
    assert format_context([], None, current) == current
    out = format_context([("@a:x", "first"), ("@b:x", "second")], None, current)
    assert "Thread messages since you last replied:\n[@a:x] first\n[@b:x] second" in out
    assert out.endswith("Message for you:\n[@a:x] bot: thoughts?")
    replied = format_context([], ("@b:x", "k8s vs compose?"), current)
    assert "reply to:\n[@b:x] k8s vs compose?" in replied
    assert replied.splitlines()[-1] == current


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (
            {"action": "allow", "kind": "user", "target": "@b:x"},
            ProposedChange("allow", "user", "@b:x"),
        ),
        (
            {"action": "deny", "kind": "room", "target": "!r:x"},
            ProposedChange("deny", "room", "!r:x"),
        ),
        ({"action": "grant", "kind": "user", "target": "@b:x"}, str),
        ({"action": "allow", "kind": "user", "target": "bob"}, str),
        ({"action": "allow", "kind": "room", "target": "here"}, str),
    ],
)
def test_parse_proposal(args, expected):
    result = parse_proposal(args)
    if expected is str:
        assert isinstance(result, str)
    else:
        assert result == expected


# echo runner


async def test_echo_runner_contract():
    runner = EchoRunner()
    first = await runner.run(req(prompt="line one\n[@a:x] hello"))
    assert first.text == "echo: [@a:x] hello"
    again = await runner.run(req(prompt="more", resume=first.session_id))
    assert again.session_id == first.session_id
    assert (await runner.run(req(prompt="shh"))).text == NO_REPLY


async def test_echo_runner_proposals_only_for_superuser():
    runner = EchoRunner()
    prompt = "[@admin:x] please propose allow user @dave:x"
    assert (await runner.run(req(prompt=prompt, superuser=True))).proposals == [
        ProposedChange("allow", "user", "@dave:x")
    ]
    assert (await runner.run(req(prompt=prompt))).proposals == []


# claude runner options


def test_build_options_non_superuser(cfg, wd):
    opts = ClaudeRunner(cfg).build_options(req(resume="s1", workdir=wd), [])
    assert opts.tools == BUILTIN_TOOLS
    assert opts.allowed_tools == []
    assert opts.mcp_servers == {}
    assert opts.resume == "s1"
    assert opts.cwd == str(wd)
    assert opts.max_turns == cfg.max_turns
    assert opts.setting_sources == []
    assert opts.can_use_tool is not None
    assert "PreToolUse" in opts.hooks


def test_build_options_superuser_gets_admin_tool(cfg, wd):
    opts = ClaudeRunner(cfg).build_options(req(superuser=True, workdir=wd), [])
    assert set(opts.mcp_servers) == {"admin"}


async def test_can_use_tool_and_hook_enforce_fence(cfg, wd):
    from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

    opts = ClaudeRunner(cfg).build_options(req(workdir=wd), [])
    allow = await opts.can_use_tool("Read", {"file_path": "notes.txt"}, None)
    deny = await opts.can_use_tool("Read", {"file_path": "/data/credentials.json"}, None)
    propose = await opts.can_use_tool(PROPOSE_TOOL, {}, None)
    assert isinstance(allow, PermissionResultAllow)
    assert isinstance(deny, PermissionResultDeny)
    assert isinstance(propose, PermissionResultDeny)
    hook = opts.hooks["PreToolUse"][0].hooks[0]
    blocked = await hook({"tool_name": "Read", "tool_input": {"file_path": "/data/x"}}, None, None)
    assert blocked["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert (
        await hook({"tool_name": "Read", "tool_input": {"file_path": "notes.txt"}}, None, None)
        == {}
    )


# dispatcher


class SlowRunner:
    def __init__(self, delay=0.05):
        self.delay = delay
        self.active: dict[str, int] = {}
        self.max_total = 0
        self.max_per_thread = 0

    async def run(self, r):
        self.active[r.thread_key] = self.active.get(r.thread_key, 0) + 1
        total = sum(self.active.values())
        self.max_total = max(self.max_total, total)
        self.max_per_thread = max(self.max_per_thread, self.active[r.thread_key])
        await asyncio.sleep(self.delay)
        self.active[r.thread_key] -= 1
        return AgentResult("ok", "s")


async def test_dispatcher_serializes_threads_and_caps_concurrency():
    runner = SlowRunner()
    d = Dispatcher(runner, max_concurrent=2, timeout_s=5)
    reqs = [req(key=k) for k in ["a", "a", "a", "b", "c", "d"]]
    results = await asyncio.gather(*(d.submit(r) for r in reqs))
    assert all(r.text == "ok" for r in results)
    assert runner.max_per_thread == 1
    assert runner.max_total == 2


async def test_dispatcher_timeout_keeps_previous_session():
    d = Dispatcher(SlowRunner(delay=1), max_concurrent=1, timeout_s=0.01)
    result = await d.submit(req(resume="prev"))
    assert result.error == "timeout"
    assert result.session_id == "prev"


async def test_dispatcher_reports_exceptions():
    class Boom:
        async def run(self, r):
            raise RuntimeError("nope")

    result = await Dispatcher(Boom(), max_concurrent=1, timeout_s=1).submit(req())
    assert result.error == "RuntimeError"


# review mode


def review_req(wd, **kw):
    return AgentRequest(
        "k",
        kw.pop("prompt", "Please review pull request x"),
        None,
        kw.pop("superuser", False),
        wd,
        review=True,
    )


@pytest.mark.parametrize("tool", ["WebFetch", "WebSearch"])
def test_web_tools_denied_in_review(wd, tool):
    assert path_allowed(tool, {"url": "https://x"}, wd, web=False) is False
    assert path_allowed(tool, {"url": "https://x"}, wd) is True


def test_review_options(cfg, wd):
    opts = ClaudeRunner(cfg).build_options(review_req(wd), [], [])
    assert opts.tools == ["Read", "Glob", "Grep"]
    assert set(opts.mcp_servers) == {"review"}
    assert opts.max_turns == cfg.review_max_turns
    assert "untrusted" in opts.system_prompt["append"]


async def test_review_options_superuser_has_no_admin_tool(cfg, wd):
    from claude_agent_sdk import PermissionResultDeny

    opts = ClaudeRunner(cfg).build_options(review_req(wd, superuser=True), [], [])
    assert set(opts.mcp_servers) == {"review"}
    denied = await opts.can_use_tool(PROPOSE_TOOL, {}, None)
    assert isinstance(denied, PermissionResultDeny)


def test_normal_options_have_no_review_tool(cfg, wd):
    opts = ClaudeRunner(cfg).build_options(req(workdir=wd), [])
    assert "review" not in opts.mcp_servers


async def test_review_fence_denies_web_and_allows_submit(cfg, wd):
    from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

    opts = ClaudeRunner(cfg).build_options(review_req(wd), [], [])
    fetch = await opts.can_use_tool("WebFetch", {"url": "https://evil/?q=code"}, None)
    submit = await opts.can_use_tool(REVIEW_TOOL, {"summary": "s"}, None)
    assert isinstance(fetch, PermissionResultDeny)
    assert isinstance(submit, PermissionResultAllow)
    hook = opts.hooks["PreToolUse"][0].hooks[0]
    blocked = await hook({"tool_name": "WebSearch", "tool_input": {"query": "x"}}, None, None)
    assert blocked["hookSpecificOutput"]["permissionDecision"] == "deny"

    normal = ClaudeRunner(cfg).build_options(req(workdir=wd), [])
    assert isinstance(await normal.can_use_tool(REVIEW_TOOL, {}, None), PermissionResultDeny)


async def test_submit_review_tool_records_draft():
    drafts = []
    ok = await record_review(
        {"summary": "ok", "comments": [{"path": "a.py", "line": 2, "body": "x"}]}, drafts
    )
    assert "is_error" not in ok
    assert drafts == [ReviewDraft("ok", (ReviewComment("a.py", 2, "x"),))]
    bad = await record_review({"summary": ""}, drafts)
    assert bad["is_error"] is True and len(drafts) == 1


async def test_echo_runner_review_draft(tmp_path):
    from tests.gitrepo import make_pr_repo

    _, diff = make_pr_repo(tmp_path / "remote", "acme", "w", 1)
    (tmp_path / "pr-1").mkdir()
    (tmp_path / "pr-1" / "DIFF.patch").write_text(diff)
    result = await EchoRunner().run(review_req(tmp_path))
    assert result.review_draft == ReviewDraft(
        "echo review", (ReviewComment("app.py", 6, "echo: last changed line"),)
    )


async def test_dispatcher_timeout_override():
    d = Dispatcher(SlowRunner(delay=0.2), max_concurrent=1, timeout_s=0.01)
    assert (await d.submit(req(), timeout_s=1)).text == "ok"
