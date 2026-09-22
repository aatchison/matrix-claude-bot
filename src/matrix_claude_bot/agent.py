"""Claude Code runner, test fake, and per-thread dispatcher."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from matrix_claude_bot.config import Config
from matrix_claude_bot.prompts import NO_REPLY, SYSTEM_PROMPT
from matrix_claude_bot.state import Kind

log = logging.getLogger(__name__)

BUILTIN_TOOLS = ["Read", "Glob", "Grep", "WebFetch", "WebSearch"]
PROPOSE_TOOL = "mcp__admin__propose_allowlist_change"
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


@dataclass
class AgentResult:
    text: str | None
    session_id: str | None
    error: str | None = None
    proposals: list[ProposedChange] = field(default_factory=list)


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


def path_allowed(tool_name: str, tool_input: dict[str, Any], workdir: Path) -> bool:
    if tool_name in ("WebFetch", "WebSearch", PROPOSE_TOOL):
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


class EchoRunner:
    """Deterministic stand-in for Claude, used by integration tests."""

    async def run(self, req: AgentRequest) -> AgentResult:
        last = req.prompt.strip().splitlines()[-1] if req.prompt.strip() else ""
        session = req.resume or f"echo-{hashlib.sha256(req.thread_key.encode()).hexdigest()[:8]}"
        proposals: list[ProposedChange] = []
        if req.superuser and "propose " in last:
            words = last.split("propose ", 1)[1].split()
            if len(words) >= 3:
                parsed = parse_proposal({"action": words[0], "kind": words[1], "target": words[2]})
                if isinstance(parsed, ProposedChange):
                    proposals.append(parsed)
        if "shh" in last:
            return AgentResult(NO_REPLY, session, proposals=proposals)
        return AgentResult(f"echo: {last}", session, proposals=proposals)


class ClaudeRunner:
    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg

    def build_options(self, req: AgentRequest, sink: list[ProposedChange]) -> Any:
        from claude_agent_sdk import (
            ClaudeAgentOptions,
            HookMatcher,
            PermissionResultAllow,
            PermissionResultDeny,
            create_sdk_mcp_server,
            tool,
        )

        workdir = req.workdir

        async def can_use_tool(name: str, tool_input: dict[str, Any], _ctx: Any) -> Any:
            if name == PROPOSE_TOOL and not req.superuser:
                return PermissionResultDeny(message="not available in this session")
            if path_allowed(name, tool_input, workdir):
                return PermissionResultAllow()
            return PermissionResultDeny(message=f"{name} is not allowed here")

        async def pre_tool_use(input_data: Any, _id: Any, _ctx: Any) -> dict[str, Any]:
            name = input_data.get("tool_name", "")
            if path_allowed(name, input_data.get("tool_input", {}), workdir):
                return {}
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": "path outside this thread's workspace",
                }
            }

        mcp_servers: dict[str, Any] = {}
        tools = list(BUILTIN_TOOLS)
        if req.superuser:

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

        return ClaudeAgentOptions(
            tools=tools,
            allowed_tools=[],
            system_prompt={"type": "preset", "preset": "claude_code", "append": SYSTEM_PROMPT},
            cwd=str(workdir),
            resume=req.resume,
            max_turns=self._cfg.max_turns,
            can_use_tool=can_use_tool,
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[pre_tool_use])]},
            mcp_servers=mcp_servers,
            setting_sources=[],
        )

    async def run(self, req: AgentRequest) -> AgentResult:
        from claude_agent_sdk import ResultMessage, SystemMessage, query

        sink: list[ProposedChange] = []
        options = self.build_options(req, sink)
        session_id = req.resume
        result: ResultMessage | None = None
        async for message in query(prompt=req.prompt, options=options):
            if isinstance(message, SystemMessage) and message.subtype == "init":
                session_id = message.data.get("session_id", session_id)
            elif isinstance(message, ResultMessage):
                result = message
        if result is None:
            return AgentResult(None, session_id, error="no result from Claude", proposals=sink)
        session_id = result.session_id or session_id
        if result.is_error:
            return AgentResult(None, session_id, error=result.subtype, proposals=sink)
        return AgentResult(result.result, session_id, proposals=sink)


class Dispatcher:
    """One run at a time per thread; at most max_concurrent runs overall."""

    def __init__(self, runner: AgentRunner, *, max_concurrent: int, timeout_s: float) -> None:
        self._runner = runner
        self._timeout_s = timeout_s
        self._slots = asyncio.Semaphore(max_concurrent)
        self._locks: dict[str, asyncio.Lock] = {}

    async def submit(self, req: AgentRequest) -> AgentResult:
        lock = self._locks.setdefault(req.thread_key, asyncio.Lock())
        async with lock, self._slots:
            try:
                return await asyncio.wait_for(self._runner.run(req), self._timeout_s)
            except TimeoutError:
                return AgentResult(None, req.resume, error="timeout")
            except Exception as err:  # noqa: BLE001 - reported back to the thread
                log.exception("agent run failed for %s", req.thread_key)
                return AgentResult(None, req.resume, error=type(err).__name__)
