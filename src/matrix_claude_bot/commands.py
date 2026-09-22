"""`!` admin commands. Callers must check the sender is a trusted superuser first."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from matrix_claude_bot.state import Kind, State, thread_key

CommandAction = Literal[
    "allow", "deny", "allowlist", "proposals", "confirm", "cancel", "model", "profile"
]

USAGE = (
    "Usage: `!allow user|room <id>`, `!deny user|room <id>` "
    "(room id may be `here`), `!allowlist`, `!proposals`, "
    "`!confirm` / `!cancel` in a proposal's thread, `!model [name]`, `!profile [name]`"
)
SETTING_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
NO_THREAD_PROPOSALS = "No pending proposals in this thread."
CANCELLED_REVIEW = "Cancelled the pending review; nothing was posted to GitHub."
USER_RE = re.compile(r"^@[^:\s]+:\S+$")
ROOM_RE = re.compile(r"^![^:\s]+:\S+$")


class CommandError(ValueError):
    pass


@dataclass(frozen=True)
class Command:
    action: CommandAction
    kind: Kind | None = None
    target: str | None = None


def is_command(body: str) -> bool:
    return body.lstrip().startswith("!")


def parse_command(body: str) -> Command | None:
    if not is_command(body):
        return None
    parts = body.split()
    name = parts[0][1:].lower()
    if name in ("model", "profile") and len(parts) <= 2:
        if len(parts) == 1:
            return Command(name)  # type: ignore[arg-type]
        if SETTING_RE.match(parts[1]):
            return Command(name, None, parts[1])  # type: ignore[arg-type]
    if name in ("allowlist", "proposals", "confirm", "cancel") and len(parts) == 1:
        return Command(name)  # type: ignore[arg-type]
    if name in ("allow", "deny") and len(parts) == 3:
        kind, target = parts[1].lower(), parts[2]
        if kind == "user" and USER_RE.match(target):
            return Command(name, "user", target)  # type: ignore[arg-type]
        if kind == "room" and (target == "here" or ROOM_RE.match(target)):
            return Command(name, "room", target)  # type: ignore[arg-type]
    raise CommandError(USAGE)


def format_change(action: str, kind: str, target: str) -> str:
    return f"!{action} {kind} {target}"


def apply_change(state: State, action: str, kind: Kind, target: str, superuser: str) -> str:
    if action == "allow":
        changed = state.allow(kind, target)
        return f"✅ Allowed {kind} {target}" if changed else f"{kind} {target} was already allowed"
    if kind == "user" and target == superuser:
        return "The superuser can't be denied."
    changed = state.deny(kind, target)
    return f"🚫 Removed {kind} {target}" if changed else f"{kind} {target} was not on the allowlist"


def execute_command(
    cmd: Command,
    *,
    state: State,
    room_id: str,
    thread_root: str,
    superuser: str,
    now: float,
    ttl_s: int,
) -> str:
    if cmd.action == "allowlist":
        lists = state.allowlist()
        users = ", ".join(lists["user"]) or "(none)"
        rooms = ", ".join(lists["room"]) or "(none)"
        return f"Superuser: {superuser}\nUsers: {users}\nRooms: {rooms}"
    if cmd.action == "proposals":
        pending = state.pending_proposals(now, ttl_s)
        if not pending:
            return "No pending proposals."
        return "\n".join(
            f"- `{format_change(p.action, p.kind, p.target)}` (in {p.room_id})" for p in pending
        )
    if cmd.action in ("confirm", "cancel"):
        pending = state.pending_in_thread(room_id, thread_root, now, ttl_s)
        cleared = cmd.action == "cancel" and state.clear_draft(thread_key(room_id, thread_root))
        if not pending:
            return CANCELLED_REVIEW if cleared else NO_THREAD_PROPOSALS
        lines = [CANCELLED_REVIEW] if cleared else []
        for p in pending:
            state.take_proposal(p.event_id, now, ttl_s)
            if cmd.action == "confirm":
                lines.append(apply_change(state, p.action, p.kind, p.target, superuser))
            else:
                lines.append(f"Cancelled `{format_change(p.action, p.kind, p.target)}`")
        return "\n".join(lines)
    assert cmd.kind is not None and cmd.target is not None
    target = room_id if cmd.target == "here" else cmd.target
    return apply_change(state, cmd.action, cmd.kind, target, superuser)
