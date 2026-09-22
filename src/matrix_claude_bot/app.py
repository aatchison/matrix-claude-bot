"""Executes router actions against the chat client and the agent dispatcher."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from typing import Protocol

from matrix_claude_bot.agent import AgentRequest, Dispatcher, normalize_reply, workdir_for
from matrix_claude_bot.commands import format_change
from matrix_claude_bot.config import Config
from matrix_claude_bot.events import Action, Event, JoinRoom, RejectInvite, Reply, RunAgent
from matrix_claude_bot.prompts import format_history, format_turn
from matrix_claude_bot.router import Router
from matrix_claude_bot.state import Proposal, State, thread_key

log = logging.getLogger(__name__)

TYPING_REFRESH_S = 20


class ChatClient(Protocol):
    user_id: str

    async def send_reply(self, room_id: str, thread_root: str, text: str) -> str: ...
    async def set_typing(self, room_id: str, on: bool) -> None: ...
    async def join(self, room_id: str) -> None: ...
    async def reject(self, room_id: str) -> None: ...
    async def thread_history(
        self, room_id: str, root: str, limit: int = 50
    ) -> list[tuple[str, str]]: ...


def proposal_text(action: str, kind: str, target: str) -> str:
    return (
        f"Proposed: `{format_change(action, kind, target)}`. "
        "Reply `!confirm` in this thread to apply it, or `!cancel`."
    )


class App:
    def __init__(
        self,
        cfg: Config,
        state: State,
        router: Router,
        dispatcher: Dispatcher,
        chat: ChatClient,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._cfg = cfg
        self._state = state
        self._router = router
        self._dispatcher = dispatcher
        self._chat = chat
        self._clock = clock
        self._tasks: set[asyncio.Task[None]] = set()

    async def on_event(self, ev: Event) -> None:
        try:
            actions = self._router.handle(ev)
        except Exception:
            # One bad event must not kill the sync loop.
            log.exception("router failed on %r", ev)
            return
        for action in actions:
            try:
                await self._execute(action)
            except Exception:
                log.exception("action failed: %r", action)

    async def drain(self, timeout_s: float | None = None) -> None:
        """Wait for in-flight agent runs; cancel whatever is left after timeout_s."""
        try:
            async with asyncio.timeout(timeout_s):
                while self._tasks:
                    await asyncio.gather(*list(self._tasks), return_exceptions=True)
        except TimeoutError:
            for task in list(self._tasks):
                task.cancel()
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def _execute(self, action: Action) -> None:
        if isinstance(action, Reply):
            await self._chat.send_reply(action.room_id, action.thread_root, action.text)
        elif isinstance(action, JoinRoom):
            await self._chat.join(action.room_id)
        elif isinstance(action, RejectInvite):
            await self._chat.reject(action.room_id)
        elif isinstance(action, RunAgent):
            task = asyncio.create_task(self._run_agent(action))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _run_agent(self, a: RunAgent) -> None:
        try:
            await self._run_agent_inner(a)
        except Exception as err:
            log.exception("agent task failed")
            with contextlib.suppress(Exception):
                await self._chat.send_reply(
                    a.room_id, a.thread_root, f"⚠️ run failed: {type(err).__name__}"
                )

    async def _run_agent_inner(self, a: RunAgent) -> None:
        key = thread_key(a.room_id, a.thread_root)
        prompt = format_turn(a.sender, a.body)
        if a.backfill:
            history = await self._chat.thread_history(a.room_id, a.thread_root)
            if history and history[-1] == (a.sender, a.body):
                history = history[:-1]
            prompt = format_history(history, prompt)
        request = AgentRequest(
            thread_key=key,
            prompt=prompt,
            resume=self._state.get_session(key),
            superuser=a.superuser,
            workdir=workdir_for(self._cfg, key),
        )
        with contextlib.suppress(Exception):
            await self._chat.set_typing(a.room_id, True)
        typing = asyncio.create_task(self._keep_typing(a.room_id))
        try:
            result = await self._dispatcher.submit(request)
        finally:
            typing.cancel()
            with contextlib.suppress(Exception):
                await self._chat.set_typing(a.room_id, False)
        if result.session_id:
            self._state.set_session(key, result.session_id)
        if result.error:
            await self._chat.send_reply(a.room_id, a.thread_root, f"⚠️ run failed: {result.error}")
        text = normalize_reply(result.text)
        if text:
            await self._chat.send_reply(a.room_id, a.thread_root, text)
        if not a.superuser:
            return
        for p in result.proposals:
            event_id = await self._chat.send_reply(
                a.room_id, a.thread_root, proposal_text(p.action, p.kind, p.target)
            )
            self._state.add_proposal(
                Proposal(
                    event_id, a.room_id, a.thread_root, p.action, p.kind, p.target, self._clock()
                )
            )

    async def _keep_typing(self, room_id: str) -> None:
        while True:
            await asyncio.sleep(TYPING_REFRESH_S)
            with contextlib.suppress(Exception):
                await self._chat.set_typing(room_id, True)
