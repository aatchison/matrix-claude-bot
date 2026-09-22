"""Access policy: who may invite, use, and administer the bot."""

from __future__ import annotations

from matrix_claude_bot.state import State


class Access:
    def __init__(self, state: State, superuser: str) -> None:
        self._state = state
        self._superuser = superuser

    def is_superuser(self, user_id: str) -> bool:
        return user_id == self._superuser

    def is_trusted_superuser(self, user_id: str, *, encrypted: bool, verified: bool) -> bool:
        return self.is_superuser(user_id) and encrypted and verified

    def is_allowed_user(self, user_id: str) -> bool:
        return self.is_superuser(user_id) or self._state.is_allowed("user", user_id)

    def can_invite(self, inviter: str, room_id: str) -> bool:
        return self.is_allowed_user(inviter) or self._state.is_allowed("room", room_id)

    def may_use(self, room_id: str, user_id: str) -> bool:
        return self._state.is_allowed("room", room_id) or self.is_allowed_user(user_id)
