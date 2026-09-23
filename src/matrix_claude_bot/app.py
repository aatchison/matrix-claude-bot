"""Executes router actions against the chat client and the agent dispatcher."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any, Protocol

from matrix_claude_bot import profiles
from matrix_claude_bot.agent import (
    AgentRequest,
    AgentResult,
    Dispatcher,
    normalize_reply,
    workdir_for,
)
from matrix_claude_bot.botconfig import BotConfig, default_bot_config
from matrix_claude_bot.commands import format_change
from matrix_claude_bot.config import Config
from matrix_claude_bot.events import (
    Action,
    Event,
    HistoryItem,
    JoinRoom,
    PublishReview,
    RejectInvite,
    Reply,
    RunAgent,
    RunReview,
)
from matrix_claude_bot.github import GitHubClient, GitHubError, NoAccess, NotFound
from matrix_claude_bot.matrix_tools import MatrixToolContext, RateLimiter, build_matrix_server
from matrix_claude_bot.prompts import format_context, format_turn
from matrix_claude_bot.review import (
    PrRef,
    ReviewDraft,
    WorkspaceError,
    commentable_lines,
    format_github_body,
    format_matrix_review,
    prepare_workspace,
    review_prompt,
    to_line_comments,
    validate_draft,
)
from matrix_claude_bot.router import Router
from matrix_claude_bot.state import Proposal, ReviewRow, State, thread_key

log = logging.getLogger(__name__)

TYPING_REFRESH_S = 20
HISTORY_LIMIT = 100


class ChatClient(Protocol):
    user_id: str

    async def send_reply(self, room_id: str, thread_root: str, text: str) -> str: ...
    async def set_typing(self, room_id: str, on: bool) -> None: ...
    async def join(self, room_id: str) -> None: ...
    async def reject(self, room_id: str) -> None: ...
    async def thread_history(
        self, room_id: str, root: str, limit: int = 100
    ) -> list[HistoryItem]: ...
    async def get_message(self, room_id: str, event_id: str) -> HistoryItem | None: ...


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
        github: GitHubClient | None = None,
        bot: BotConfig | None = None,
    ) -> None:
        self._cfg = cfg
        self._state = state
        self._router = router
        self._dispatcher = dispatcher
        self._chat = chat
        self._clock = clock
        self._github = github
        self._bot = bot or default_bot_config()
        self._tasks: set[asyncio.Task[None]] = set()
        self._thread_locks: dict[str, asyncio.Lock] = {}
        self._create_limiter = RateLimiter()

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
            self._spawn(self._run_agent_inner(action), action.room_id, action.thread_root)
        elif isinstance(action, RunReview):
            self._spawn(self._run_review(action), action.room_id, action.thread_root)
        elif isinstance(action, PublishReview):
            self._spawn(self._publish_review(action), action.room_id, action.thread_root)

    def _spawn(self, coro: Coroutine[Any, Any, None], room_id: str, thread_root: str) -> None:
        async def guarded() -> None:
            try:
                await coro
            except Exception as err:
                log.exception("background task failed")
                with contextlib.suppress(Exception):
                    await self._chat.send_reply(
                        room_id, thread_root, f"⚠️ run failed: {type(err).__name__}"
                    )

        task = asyncio.create_task(guarded())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _context_prompt(self, a: RunAgent, key: str) -> str:
        current = format_turn(a.sender, a.body)
        unseen: list[HistoryItem] = []
        if a.thread_root != a.event_id:
            history = await self._chat.thread_history(a.room_id, a.thread_root, HISTORY_LIMIT)
            ids = [h.event_id for h in history]
            seen = self._state.get_seen(key)
            start = ids.index(seen) + 1 if seen in ids else 0
            end = ids.index(a.event_id) if a.event_id in ids else len(history)
            unseen = [h for h in history[start:end] if h.sender != self._chat.user_id]
        replied: tuple[str, str] | None = None
        if a.reply_to and a.reply_to not in {h.event_id for h in unseen}:
            target = await self._chat.get_message(a.room_id, a.reply_to)
            if target is not None:
                replied = (target.sender, target.body)
        return format_context([(h.sender, h.body) for h in unseen], replied, current)

    async def _run_agent_inner(self, a: RunAgent) -> None:
        key = thread_key(a.room_id, a.thread_root)
        # Build context and run under one lock so concurrent messages in a thread
        # don't both claim the same unseen history.
        async with self._thread_locks.setdefault(key, asyncio.Lock()):
            await self._run_agent_locked(a, key)

    async def _settings(
        self, room_id: str, thread_root: str, key: str, review: bool
    ) -> profiles.RunSettings:
        settings = profiles.resolve(self._bot, self._state, room_id, key, review)
        if settings.stale_model:
            if self._state.thread_model(key) == settings.stale_model:
                self._state.set_thread_model(key, None)
            if self._state.room_model(room_id) == settings.stale_model:
                self._state.set_room_model(room_id, None)
            using = settings.model.name if settings.model else "the default model"
            await self._chat.send_reply(
                room_id,
                thread_root,
                f"Model `{settings.stale_model}` isn't available in this room anymore; "
                f"using `{using}`.",
            )
        return settings

    def _builtin_mcp(
        self, settings: profiles.RunSettings, room_id: str, requester: str
    ) -> tuple[dict[str, Any], MatrixToolContext | None]:
        servers: dict[str, Any] = {}
        ctx = None
        for server in settings.mcp:
            if server.type == "builtin" and server.name == "matrix":
                ctx = MatrixToolContext(
                    self._chat,
                    self._state,
                    room_id,
                    requester,
                    settings.review,
                    self._create_limiter,
                    self._clock,
                )
                servers["matrix"] = build_matrix_server(ctx, server)
        return servers, ctx

    def _builtin_kwargs(
        self, settings: profiles.RunSettings, room_id: str, requester: str
    ) -> dict[str, Any]:
        servers, ctx = self._builtin_mcp(settings, room_id, requester)
        return {"builtin_mcp": servers, "matrix_ctx": ctx}

    def _match_endpoint(self, key: str, settings: profiles.RunSettings) -> None:
        """Sessions don't carry across providers: reset if this run's endpoint changed.

        Covers every way the model can change (thread `model`, `!model`, `!profile`,
        or a config edit), not just the thread command.
        """
        endpoint = "|".join(profiles.endpoint_key(settings.model))
        previous = self._state.session_endpoint(key)
        if previous is not None and previous != endpoint:
            self._state.clear_session(key)
            self._state.clear_seen(key)
        self._state.set_session_endpoint(key, endpoint)

    async def _review_settings(self, a: RunReview, key: str) -> profiles.RunSettings:
        settings = await self._settings(a.room_id, a.thread_root, key, True)
        self._match_endpoint(key, settings)
        return settings

    async def _run_agent_locked(self, a: RunAgent, key: str) -> None:
        review = self._state.get_review(key)
        settings = await self._settings(a.room_id, a.thread_root, key, review is not None)
        self._match_endpoint(key, settings)
        prompt = await self._context_prompt(a, key)
        request = AgentRequest(
            thread_key=key,
            prompt=prompt,
            resume=self._state.get_session(key),
            superuser=a.superuser,
            workdir=workdir_for(self._cfg, key),
            review=review is not None,
            settings=settings,
            **self._builtin_kwargs(settings, a.room_id, a.sender),
        )
        result = await self._dispatch(request, a.room_id)
        if a.event_id:
            self._state.set_seen(key, a.event_id)
        await self._handle_result(a.room_id, a.thread_root, key, a.superuser, result, review)

    async def _dispatch(self, request: AgentRequest, room_id: str) -> AgentResult:
        timeout = self._cfg.review_timeout_s if request.review else None
        with contextlib.suppress(Exception):
            await self._chat.set_typing(room_id, True)
        typing = asyncio.create_task(self._keep_typing(room_id))
        try:
            return await self._dispatcher.submit(request, timeout_s=timeout)
        finally:
            typing.cancel()
            with contextlib.suppress(Exception):
                await self._chat.set_typing(room_id, False)

    async def _handle_result(
        self,
        room_id: str,
        thread_root: str,
        key: str,
        superuser: bool,
        result: AgentResult,
        review: ReviewRow | None,
    ) -> None:
        if result.session_id:
            self._state.set_session(key, result.session_id)
        if result.error:
            await self._chat.send_reply(room_id, thread_root, f"⚠️ run failed: {result.error}")
        if review is not None and result.review_draft is not None:
            await self._post_draft(review, result.review_draft)
        else:
            text = normalize_reply(result.text)
            if text:
                await self._chat.send_reply(room_id, thread_root, text)
        if not superuser or review is not None:
            return
        for p in result.proposals:
            event_id = await self._chat.send_reply(
                room_id, thread_root, proposal_text(p.action, p.kind, p.target)
            )
            self._state.add_proposal(
                Proposal(event_id, room_id, thread_root, p.action, p.kind, p.target, self._clock())
            )

    # --- reviews ----------------------------------------------------------

    def _review_lines(self, review: ReviewRow) -> dict[str, set[int]]:
        patch = Path(review.checkout) / "DIFF.patch"
        return commentable_lines(patch.read_text()) if patch.exists() else {}

    async def _post_draft(self, review: ReviewRow, draft: ReviewDraft) -> None:
        self._state.set_draft(review.thread_key, draft.to_json(), self._clock())
        valid, folded = validate_draft(draft, self._review_lines(review))
        ref = PrRef(review.owner, review.repo, review.number)
        files_url = f"https://github.com/{review.owner}/{review.repo}/pull/{review.number}/files"
        text = format_matrix_review(ref, review.head_sha, draft.summary, valid, folded, files_url)
        await self._chat.send_reply(review.room_id, review.thread_root, text)

    async def _run_review(self, a: RunReview) -> None:
        say = lambda text: self._chat.send_reply(a.room_id, a.thread_root, text)  # noqa: E731
        if self._github is None:
            await say("GitHub reviews aren't configured on this bot.")
            return
        ref = PrRef(a.owner, a.repo, a.number)
        key = thread_key(a.room_id, a.thread_root)
        token = ""
        try:
            pr = await self._github.get_pr(a.owner, a.repo, a.number)
            if pr.state != "open":
                await say(f"{ref} is {'merged' if pr.merged else 'closed'}; not reviewing it.")
                return
            diff = await self._github.get_diff(a.owner, a.repo, a.number)
            if len(diff.encode()) > self._cfg.review_max_diff_bytes:
                limit_kb = self._cfg.review_max_diff_bytes // 1000
                await say(f"The diff for {ref} is too large to review (over {limit_kb} kB).")
                return
            token = await self._github.installation_token(a.owner, a.repo)
            await say(f"Reviewing {ref} at `{pr.head_sha[:7]}`…")
            workdir = workdir_for(self._cfg, key)
            ws = await prepare_workspace(workdir, ref, pr, diff, token, self._cfg.github_git_base)
        except NoAccess:
            await say(
                f"I don't have access to {a.owner}/{a.repo} (the GitHub App isn't installed)."
            )
            return
        except NotFound:
            await say(f"{ref} not found.")
            return
        except GitHubError as err:
            await say(f"GitHub error {err.status}: {err.message}")
            return
        except WorkspaceError as err:
            message = str(err).replace(token, "***") if token else str(err)
            await say(f"Couldn't fetch {ref}: {message}")
            return
        self._state.start_review(
            key, a.room_id, a.thread_root, a.owner, a.repo, a.number, ws.head_sha, str(ws.root)
        )
        review = self._state.get_review(key)
        settings = await self._review_settings(a, key)  # may reset the session: do it first
        request = AgentRequest(
            thread_key=key,
            prompt=review_prompt(ref, ws, workdir, a.sender),
            resume=self._state.get_session(key),
            superuser=a.superuser,
            workdir=workdir,
            review=True,
            settings=settings,
            **self._builtin_kwargs(settings, a.room_id, a.sender),
        )
        result = await self._dispatch(request, a.room_id)
        await self._handle_result(a.room_id, a.thread_root, key, a.superuser, result, review)

    async def _publish_review(self, a: PublishReview) -> None:
        say = lambda text: self._chat.send_reply(a.room_id, a.thread_root, text)  # noqa: E731
        key = thread_key(a.room_id, a.thread_root)
        review = self._state.pending_draft(key, self._clock(), self._cfg.proposal_ttl_s)
        if review is None or review.draft_json is None:
            await say("No pending review in this thread.")
            return
        if self._github is None:
            await say("GitHub reviews aren't configured on this bot.")
            return
        ref = PrRef(review.owner, review.repo, review.number)
        try:
            pr = await self._github.get_pr(review.owner, review.repo, review.number)
            if pr.head_sha != review.head_sha:
                await say(
                    f"{ref} has new commits since this review (`{review.head_sha[:7]}` → "
                    f"`{pr.head_sha[:7]}`); ask me to review it again."
                )
                return
            if pr.state != "open":
                await say(f"{ref} is {'merged' if pr.merged else 'closed'}; not posting.")
                return
            draft = ReviewDraft.from_json(review.draft_json)
            valid, folded = validate_draft(draft, self._review_lines(review))
            url = await self._github.create_comment_review(
                review.owner,
                review.repo,
                review.number,
                commit_id=review.head_sha,
                body=format_github_body(draft.summary, folded),
                comments=to_line_comments(valid),
            )
        except GitHubError as err:
            await say(f"GitHub rejected the review ({err.status}): {err.message}")
            return
        self._state.clear_draft(key)
        await say(f"Posted the review as a comment: {url}\nTo approve, use GitHub: {pr.files_url}")

    async def _keep_typing(self, room_id: str) -> None:
        while True:
            await asyncio.sleep(TYPING_REFRESH_S)
            with contextlib.suppress(Exception):
                await self._chat.set_typing(room_id, True)
