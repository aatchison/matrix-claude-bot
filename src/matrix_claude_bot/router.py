"""Pure routing: turn one incoming event into a list of actions."""

from __future__ import annotations

import re
import time
from collections.abc import Callable

from matrix_claude_bot.access import Access
from matrix_claude_bot.commands import (
    CommandError,
    apply_change,
    execute_command,
    is_command,
    parse_command,
)
from matrix_claude_bot.config import Config
from matrix_claude_bot.events import (
    Action,
    Event,
    Invite,
    JoinRoom,
    Message,
    Reaction,
    RejectInvite,
    Reply,
    RunAgent,
)
from matrix_claude_bot.state import State, thread_key

CONFIRM_KEYS = {"✅", "✔️", "✔"}
NEED_ENCRYPTION = "Admin commands only work in encrypted rooms."
NEED_VERIFIED = "Admin commands need a verified device."
LEFT_THREAD = "Okay, I've stopped following this thread. Mention me if you need me."


class Router:
    def __init__(
        self,
        cfg: Config,
        state: State,
        access: Access,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._cfg = cfg
        self._state = state
        self._access = access
        self._clock = clock
        names = [re.escape(cfg.bot_user_id), re.escape(cfg.bot_display_name)]
        alt = "|".join(names)
        self._mention_re = re.compile(rf"(?<![\w@]){'(?:' + alt + ')'}(?!\w)", re.IGNORECASE)
        self._leading_re = re.compile(rf"^\s*(?:{alt})\s*[:,]?\s*", re.IGNORECASE)

    def handle(self, ev: Event) -> list[Action]:
        if isinstance(ev, Invite):
            return self._invite(ev)
        if ev.sender == self._cfg.bot_user_id or not self._state.mark_processed(ev.event_id):
            return []
        if isinstance(ev, Reaction):
            return self._reaction(ev)
        return self._message(ev)

    def _invite(self, ev: Invite) -> list[Action]:
        if not self._access.can_invite(ev.inviter, ev.room_id):
            return [RejectInvite(ev.room_id)]
        if self._access.is_allowed_user(ev.inviter):
            self._state.allow("room", ev.room_id)
        return [JoinRoom(ev.room_id)]

    def _reaction(self, ev: Reaction) -> list[Action]:
        if ev.key.replace("️", "") not in {k.replace("️", "") for k in CONFIRM_KEYS}:
            return []
        if not self._access.is_trusted_superuser(
            ev.sender, encrypted=ev.encrypted, verified=ev.verified
        ):
            return []
        proposal = self._state.take_proposal(ev.relates_to, self._clock(), self._cfg.proposal_ttl_s)
        if proposal is None:
            return []
        text = apply_change(
            self._state, proposal.action, proposal.kind, proposal.target, self._cfg.superuser
        )
        return [Reply(proposal.room_id, proposal.thread_root, text)]

    def _message(self, ev: Message) -> list[Action]:
        root = ev.thread_root or ev.event_id
        if is_command(ev.body):
            return self._command(ev, root)
        if not self._access.may_use(ev.room_id, ev.sender):
            return []
        key = thread_key(ev.room_id, root)
        mentioned = self._is_mentioned(ev)
        if not (mentioned or ev.is_dm or self._state.is_followed(key)):
            return []
        superuser = self._access.is_trusted_superuser(
            ev.sender, encrypted=ev.encrypted, verified=ev.verified
        )
        word = self._leading_word(ev.body) if mentioned else None
        if word == "join":
            self._state.follow(key)
            return [
                RunAgent(
                    ev.room_id, root, ev.sender, ev.body, superuser, ev.thread_root is not None
                )
            ]
        if word == "leave":
            self._state.unfollow(key)
            return [Reply(ev.room_id, root, LEFT_THREAD)]
        return [RunAgent(ev.room_id, root, ev.sender, ev.body, superuser)]

    def _command(self, ev: Message, root: str) -> list[Action]:
        if not self._access.is_superuser(ev.sender):
            return []
        if not ev.encrypted:
            return [Reply(ev.room_id, root, NEED_ENCRYPTION)]
        if not ev.verified:
            return [Reply(ev.room_id, root, NEED_VERIFIED)]
        try:
            cmd = parse_command(ev.body)
        except CommandError as err:
            return [Reply(ev.room_id, root, str(err))]
        assert cmd is not None
        text = execute_command(
            cmd,
            state=self._state,
            room_id=ev.room_id,
            superuser=self._cfg.superuser,
            now=self._clock(),
            ttl_s=self._cfg.proposal_ttl_s,
        )
        return [Reply(ev.room_id, root, text)]

    def _is_mentioned(self, ev: Message) -> bool:
        return self._cfg.bot_user_id in ev.mentions or bool(self._mention_re.search(ev.body))

    def _leading_word(self, body: str) -> str | None:
        match = self._leading_re.match(body)
        if not match:
            return None
        rest = body[match.end() :].strip().lower().rstrip(".!")
        return rest if rest in ("join", "leave") else None
