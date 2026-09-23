"""Claude Code runner, test fake, and per-thread dispatcher."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from matrix_claude_bot.botconfig import BotConfig, default_bot_config
from matrix_claude_bot.config import Config
from matrix_claude_bot.profiles import RunSettings, endpoint_key
from matrix_claude_bot.prompts import NO_REPLY, REVIEW_PROMPT_ADDENDUM, SYSTEM_PROMPT
from matrix_claude_bot.review import (
    ReviewComment,
    ReviewDraft,
    commentable_lines,
    draft_from_tool_args,
)
from matrix_claude_bot.runsettings import (
    AGENT_TOOLS,
    mcp_config,
    mcp_tool_allowed,
    model_id,
    run_env,
    subagent_tools,
)
from matrix_claude_bot.state import Kind

log = logging.getLogger(__name__)

BUILTIN_TOOLS = ["Read", "Glob", "Grep", "WebFetch", "WebSearch"]
REVIEW_BUILTIN_TOOLS = ["Read", "Glob", "Grep"]
WEB_TOOLS = {"WebFetch", "WebSearch"}
PROPOSE_TOOL = "mcp__admin__propose_allowlist_change"
REVIEW_TOOL = "mcp__review__submit_review"
SUBMIT_REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string", "description": "Overall assessment, a few sentences"},
        "comments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "line": {"type": "integer"},
                    "body": {"type": "string"},
                },
                "required": ["path", "line", "body"],
            },
        },
    },
    "required": ["summary"],
}
PATH_TOOLS = {"Read", "Glob", "Grep"}
PATH_KEYS = ("file_path", "path")
# Glob/Grep pattern arguments that are resolved against the search root.
PATTERN_KEYS = ("pattern", "glob")


@dataclass(frozen=True)
class ProposedChange:
    action: Literal["allow", "deny"]
    kind: Kind
    target: str


@dataclass(frozen=True)
class AgentRequest:
    thread_key: str
    prompt: str
    resume: str | None
    superuser: bool
    workdir: Path
    review: bool = False
    settings: RunSettings | None = None
    # In-process MCP servers built by the App for this run (e.g. the matrix builtin).
    builtin_mcp: dict[str, Any] = field(default_factory=dict)
    # The matrix tools' context, so EchoRunner can exercise them without an SDK session.
    matrix_ctx: Any = None


@dataclass
class AgentResult:
    text: str | None
    session_id: str | None
    error: str | None = None
    proposals: list[ProposedChange] = field(default_factory=list)
    review_draft: ReviewDraft | None = None


class AgentRunner(Protocol):
    async def run(self, req: AgentRequest) -> AgentResult: ...


def workdir_for(cfg: Config, thread_key: str) -> Path:
    digest = hashlib.sha256(thread_key.encode()).hexdigest()[:16]
    path = cfg.work_dir / "threads" / digest
    path.mkdir(parents=True, exist_ok=True)
    return path


def normalize_reply(text: str | None) -> str | None:
    """None means post nothing."""
    if text is None or not text.strip() or text.strip() == NO_REPLY:
        return None
    return text.strip()


def _pattern_escapes(pattern: str) -> bool:
    if pattern.startswith(("/", "~", "\\")):
        return True
    return ".." in pattern.replace("\\", "/").split("/")


def path_allowed(
    tool_name: str,
    tool_input: dict[str, Any],
    workdir: Path,
    *,
    web: bool = True,
    extra: Callable[[str], bool] | None = None,
) -> bool:
    if tool_name in WEB_TOOLS:
        return web
    if tool_name in (PROPOSE_TOOL, REVIEW_TOOL):
        return True
    if extra is not None and extra(tool_name):
        return True
    if tool_name not in PATH_TOOLS:
        return False
    # Grep's `pattern` is a regex, not a path; only Glob's pattern and Grep's glob filter are paths.
    pattern_keys = ("glob",) if tool_name == "Grep" else PATTERN_KEYS
    for key in pattern_keys:
        value = tool_input.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or _pattern_escapes(value):
            return False
    root = workdir.resolve()
    for key in PATH_KEYS:
        value = tool_input.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            return False
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = root / candidate
        resolved = candidate.resolve()
        if resolved != root and root not in resolved.parents:
            return False
    return True


def parse_proposal(args: dict[str, Any]) -> ProposedChange | str:
    """Return a ProposedChange, or an error message for Claude."""
    from matrix_claude_bot.commands import ROOM_RE, USER_RE

    action, kind, target = args.get("action"), args.get("kind"), str(args.get("target", ""))
    if action not in ("allow", "deny"):
        return "action must be 'allow' or 'deny'"
    if kind == "user" and USER_RE.match(target):
        return ProposedChange(action, "user", target)
    if kind == "room" and ROOM_RE.match(target):
        return ProposedChange(action, "room", target)
    return "kind must be 'user' (@user:server) or 'room' (!room:server)"


async def record_review(args: dict[str, Any], drafts: list[ReviewDraft]) -> dict[str, Any]:
    """submit_review tool body: validate and record a draft; errors go back to Claude."""
    parsed = draft_from_tool_args(args)
    if isinstance(parsed, str):
        return {"content": [{"type": "text", "text": parsed}], "is_error": True}
    drafts.append(parsed)
    text = "Review recorded. It will be shown in the thread for the superuser."
    return {"content": [{"type": "text", "text": text}]}


class EchoRunner:
    """Deterministic stand-in for Claude, used by integration tests."""

    async def run(self, req: AgentRequest) -> AgentResult:
        session = req.resume or f"echo-{hashlib.sha256(req.thread_key.encode()).hexdigest()[:8]}"
        if req.review and "Please review pull request" in req.prompt:
            return AgentResult("echo: reviewed", session, review_draft=self._echo_draft(req))
        last = req.prompt.strip().splitlines()[-1] if req.prompt.strip() else ""
        proposals: list[ProposedChange] = []
        if req.superuser and "propose " in last:
            words = last.split("propose ", 1)[1].split()
            if len(words) >= 3:
                parsed = parse_proposal({"action": words[0], "kind": words[1], "target": words[2]})
                if isinstance(parsed, ProposedChange):
                    proposals.append(parsed)
        if "shh" in last:
            return AgentResult(NO_REPLY, session, proposals=proposals)
        if "make thread:" in last and req.matrix_ctx is not None:
            from matrix_claude_bot.matrix_tools import create_thread

            title, _, seed = last.split("make thread:", 1)[1].partition("|")
            out = await create_thread(
                req.matrix_ctx, {"title": title.strip(), "seed": seed.strip()}
            )
            return AgentResult(f"echo: {out['content'][0]['text']}", session)
        text = f"echo: {last}"
        if req.prompt.startswith("Thread messages since you last replied:"):
            context = req.prompt.split("\n\n", 1)[0].splitlines()[1:]
            text += f"\n(context: {len(context)} earlier messages)"
        return AgentResult(text, session, proposals=proposals)

    @staticmethod
    def _echo_draft(req: AgentRequest) -> ReviewDraft:
        comments: list[ReviewComment] = []
        for patch in sorted(req.workdir.glob("pr-*/DIFF.patch")):
            for path, lines in sorted(commentable_lines(patch.read_text()).items()):
                if lines:
                    comments.append(ReviewComment(path, max(lines), "echo: last changed line"))
                    break
        return ReviewDraft("echo review", tuple(comments))


class ClaudeRunner:
    def __init__(self, cfg: Config, bot: BotConfig | None = None) -> None:
        self._cfg = cfg
        self._bot = bot or default_bot_config()

    def build_options(
        self,
        req: AgentRequest,
        sink: list[ProposedChange],
        drafts: list[ReviewDraft] | None = None,
    ) -> Any:
        from claude_agent_sdk import (
            AgentDefinition,
            ClaudeAgentOptions,
            HookMatcher,
            PermissionResultAllow,
            PermissionResultDeny,
            create_sdk_mcp_server,
            tool,
        )

        workdir = req.workdir
        settings = req.settings
        mcp_allowed = mcp_tool_allowed(settings)
        has_subagents = bool(settings and settings.subagents)

        def extra(name: str) -> bool:
            return mcp_allowed(name) or (has_subagents and name in AGENT_TOOLS)

        web = not req.review
        # Review threads contain attacker-controlled PR content: no admin tools there.
        admin_tools = req.superuser and not req.review
        drafts = drafts if drafts is not None else []

        async def can_use_tool(name: str, tool_input: dict[str, Any], _ctx: Any) -> Any:
            if name == PROPOSE_TOOL and not admin_tools:
                return PermissionResultDeny(message="not available in this session")
            if name == REVIEW_TOOL and not req.review:
                return PermissionResultDeny(message="not available in this session")
            if path_allowed(name, tool_input, workdir, web=web, extra=extra):
                return PermissionResultAllow()
            return PermissionResultDeny(message=f"{name} is not allowed here")

        async def pre_tool_use(input_data: Any, _id: Any, _ctx: Any) -> dict[str, Any]:
            name = input_data.get("tool_name", "")
            if path_allowed(name, input_data.get("tool_input", {}), workdir, web=web, extra=extra):
                return {}
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": "path outside this thread's workspace",
                }
            }

        mcp_servers: dict[str, Any] = {}
        tools = list(REVIEW_BUILTIN_TOOLS if req.review else BUILTIN_TOOLS)
        if req.review:

            @tool(
                "submit_review",
                "Submit your review of the pull request: a summary and line comments on "
                "lines in DIFF.patch (new-file line numbers). Call once per review.",
                SUBMIT_REVIEW_SCHEMA,
            )
            async def submit_review(args: dict[str, Any]) -> dict[str, Any]:
                return await record_review(args, drafts)

            mcp_servers["review"] = create_sdk_mcp_server("review", tools=[submit_review])
        if admin_tools:

            @tool(
                "propose_allowlist_change",
                "Propose adding or removing a Matrix user (@user:server) or room "
                "(!room:server) on the bot's allowlist. The superuser must reply "
                "!confirm before anything changes.",
                {"action": str, "kind": str, "target": str},
            )
            async def propose(args: dict[str, Any]) -> dict[str, Any]:
                parsed = parse_proposal(args)
                if isinstance(parsed, str):
                    return {"content": [{"type": "text", "text": parsed}], "is_error": True}
                sink.append(parsed)
                text = "Proposal recorded; it will be posted for the superuser to !confirm."
                return {"content": [{"type": "text", "text": text}]}

            mcp_servers["admin"] = create_sdk_mcp_server("admin", tools=[propose])

        agents: dict[str, Any] | None = None
        if settings is not None:
            for server in settings.mcp:
                if server.type == "builtin":
                    if server.name in req.builtin_mcp:
                        mcp_servers[server.name] = req.builtin_mcp[server.name]
                else:
                    mcp_servers[server.name] = mcp_config(server)
            if settings.subagents:
                tools.append("Agent")
                agents = {}
                for a in settings.subagents:
                    sub_model = self._bot.models.get(a.model) if a.model else None
                    same_endpoint = sub_model is not None and endpoint_key(
                        sub_model
                    ) == endpoint_key(settings.model)
                    agents[a.name] = AgentDefinition(
                        description=a.description,
                        prompt=a.prompt,
                        tools=subagent_tools(a.tools, set(tools), settings),
                        model=model_id(sub_model) if same_endpoint else "inherit",
                    )
        model = settings.model if settings else None
        return ClaudeAgentOptions(
            tools=tools,
            model=model_id(model),
            env=run_env(model, self._bot.gateway, os.environ),
            agents=agents,
            allowed_tools=[],
            system_prompt={
                "type": "preset",
                "preset": "claude_code",
                "append": SYSTEM_PROMPT + (REVIEW_PROMPT_ADDENDUM if req.review else ""),
            },
            cwd=str(workdir),
            resume=req.resume,
            max_turns=self._cfg.review_max_turns if req.review else self._cfg.max_turns,
            can_use_tool=can_use_tool,
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[pre_tool_use])]},
            mcp_servers=mcp_servers,
            setting_sources=[],
            cli_path=self._cfg.claude_cli_path,
        )

    async def run(self, req: AgentRequest) -> AgentResult:
        from claude_agent_sdk import ResultMessage, SystemMessage, query

        sink: list[ProposedChange] = []
        drafts: list[ReviewDraft] = []
        options = self.build_options(req, sink, drafts)
        session_id = req.resume
        result: ResultMessage | None = None
        async for message in query(prompt=req.prompt, options=options):
            if isinstance(message, SystemMessage) and message.subtype == "init":
                session_id = message.data.get("session_id", session_id)
            elif isinstance(message, ResultMessage):
                result = message
        draft = drafts[-1] if drafts else None
        if result is None:
            return AgentResult(
                None, session_id, error="no result from Claude", proposals=sink, review_draft=draft
            )
        session_id = result.session_id or session_id
        if result.is_error:
            return AgentResult(
                None, session_id, error=result.subtype, proposals=sink, review_draft=draft
            )
        return AgentResult(result.result, session_id, proposals=sink, review_draft=draft)


class Dispatcher:
    """One run at a time per thread; at most max_concurrent runs overall."""

    def __init__(self, runner: AgentRunner, *, max_concurrent: int, timeout_s: float) -> None:
        self._runner = runner
        self._timeout_s = timeout_s
        self._slots = asyncio.Semaphore(max_concurrent)
        self._locks: dict[str, asyncio.Lock] = {}

    async def submit(self, req: AgentRequest, timeout_s: float | None = None) -> AgentResult:
        lock = self._locks.setdefault(req.thread_key, asyncio.Lock())
        async with lock, self._slots:
            try:
                return await asyncio.wait_for(self._runner.run(req), timeout_s or self._timeout_s)
            except TimeoutError:
                return AgentResult(None, req.resume, error="timeout")
            except Exception as err:  # noqa: BLE001 - reported back to the thread
                log.exception("agent run failed for %s", req.thread_key)
                return AgentResult(None, req.resume, error=type(err).__name__)
