"""matrix-nio integration: client construction, event conversion, and sending."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from pathlib import Path

import markdown
from nio import (
    AsyncClient,
    AsyncClientConfig,
    InviteMemberEvent,
    JoinResponse,
    MatrixRoom,
    MegolmEvent,
    RoomGetEventResponse,
    RoomMessagesResponse,
    RoomMessageText,
    RoomSendResponse,
    SyncError,
)
from nio.api import RelationshipType

from matrix_claude_bot.config import Config
from matrix_claude_bot.events import Event, HistoryItem, Invite, Message

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Credentials:
    """Same keys matrix-commander writes to credentials.json."""

    homeserver: str
    user_id: str
    device_id: str
    access_token: str


def load_credentials(path: Path) -> Credentials:
    data = json.loads(path.read_text())
    return Credentials(
        homeserver=data["homeserver"],
        user_id=data["user_id"],
        device_id=data["device_id"],
        access_token=data["access_token"],
    )


def save_credentials(path: Path, creds: Credentials) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(asdict(creds), f, indent=2)


def client_config() -> AsyncClientConfig:
    return AsyncClientConfig(store_sync_tokens=True, encryption_enabled=True)


def open_client(creds: Credentials, store_path: Path) -> AsyncClient:
    """Build a logged-in client backed by the persistent E2EE store."""
    store_path.mkdir(parents=True, exist_ok=True)
    client = AsyncClient(
        creds.homeserver,
        creds.user_id,
        device_id=creds.device_id,
        store_path=str(store_path),
        config=client_config(),
    )
    client.restore_login(creds.user_id, creds.device_id, creds.access_token)
    return client


# --- nio <-> events conversion ---------------------------------------------

REPLY_CHUNK_CHARS = 12000


def _strip_reply_fallback(body: str) -> str:
    """Drop the '> <@user> quoted text' prefix clients add to rich replies."""
    lines = body.split("\n")
    if not lines or not lines[0].startswith("> "):
        return body
    i = 0
    while i < len(lines) and lines[i].startswith(">"):
        i += 1
    return "\n".join(lines[i:]).lstrip("\n")


def to_message(room: MatrixRoom, event: RoomMessageText) -> Message | None:
    content = event.source.get("content", {})
    relates = content.get("m.relates_to") or {}
    if relates.get("rel_type") == "m.replace":
        return None
    thread_root = relates.get("event_id") if relates.get("rel_type") == "m.thread" else None
    reply_to = (relates.get("m.in_reply_to") or {}).get("event_id")
    if relates.get("is_falling_back") or reply_to == thread_root:
        reply_to = None  # thread fallback, not a real reply
    mentions = (content.get("m.mentions") or {}).get("user_ids") or []
    return Message(
        room_id=room.room_id,
        event_id=event.event_id,
        sender=event.sender,
        body=_strip_reply_fallback(event.body or ""),
        thread_root=thread_root,
        mentions=tuple(m for m in mentions if isinstance(m, str)),
        encrypted=bool(event.decrypted),
        verified=bool(event.decrypted and event.verified),
        reply_to=reply_to if isinstance(reply_to, str) else None,
    )


def to_invite(room: MatrixRoom, event: InviteMemberEvent, bot_user_id: str) -> Invite | None:
    if event.state_key != bot_user_id or event.membership != "invite":
        return None
    is_direct = bool(event.content.get("is_direct"))
    return Invite(room_id=room.room_id, inviter=event.sender, is_direct=is_direct)


def render_reply(text: str, thread_root: str) -> dict:
    return {
        "msgtype": "m.text",
        "body": text,
        "format": "org.matrix.custom.html",
        "formatted_body": markdown.markdown(text, extensions=["fenced_code", "tables"]),
        "m.relates_to": {
            "rel_type": "m.thread",
            "event_id": thread_root,
            "is_falling_back": True,
            "m.in_reply_to": {"event_id": thread_root},
        },
    }


def chunk_text(text: str, limit: int = REPLY_CHUNK_CHARS) -> list[str]:
    chunks: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    chunks.append(text)
    return chunks


class MatrixError(RuntimeError):
    pass


class NioChatClient:
    """Owns the nio client, the sync loop, and all sends."""

    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self.client = open_client(load_credentials(cfg.credentials_path), cfg.store_path)
        self.user_id = self.client.user_id

    async def start(self, on_event: Callable[[Event], Awaitable[None]]) -> None:
        # First sync without callbacks so the backlog isn't treated as new messages.
        first = await self.client.sync(timeout=0, full_state=True)
        if isinstance(first, SyncError):
            raise MatrixError(f"initial sync failed: {first.message}")
        if self.client.should_upload_keys:
            await self.client.keys_upload()
        log.info("synced as %s (device %s)", self.user_id, self.client.device_id)

        async def on_text(room: MatrixRoom, event: RoomMessageText) -> None:
            msg = to_message(room, event)
            if msg is not None:
                await on_event(msg)

        async def on_invite(room: MatrixRoom, event: InviteMemberEvent) -> None:
            invite = to_invite(room, event, self.user_id)
            if invite is not None:
                await on_event(invite)

        async def on_undecryptable(room: MatrixRoom, event: MegolmEvent) -> None:
            log.warning(
                "could not decrypt %s in %s from %s", event.event_id, room.room_id, event.sender
            )

        self.client.add_event_callback(on_text, RoomMessageText)
        self.client.add_event_callback(on_invite, InviteMemberEvent)
        self.client.add_event_callback(on_undecryptable, MegolmEvent)
        await self.client.sync_forever(timeout=30000, full_state=False)

    async def close(self) -> None:
        await self.client.close()

    async def _send(self, room_id: str, content: dict) -> str:
        resp = await self.client.room_send(
            room_id, "m.room.message", content, ignore_unverified_devices=True
        )
        if not isinstance(resp, RoomSendResponse):
            raise MatrixError(f"send to {room_id} failed: {resp}")
        return resp.event_id

    async def send_reply(self, room_id: str, thread_root: str, text: str) -> str:
        event_id = ""
        for chunk in chunk_text(text):
            event_id = await self._send(room_id, render_reply(chunk, thread_root))
        return event_id

    async def set_typing(self, room_id: str, on: bool) -> None:
        await self.client.room_typing(room_id, typing_state=on, timeout=30000)

    async def join(self, room_id: str) -> None:
        resp = await self.client.join(room_id)
        if not isinstance(resp, JoinResponse):
            raise MatrixError(f"join {room_id} failed: {resp}")

    async def reject(self, room_id: str) -> None:
        await self.client.room_leave(room_id)

    def _plain(self, event: object) -> object:
        if isinstance(event, MegolmEvent):
            return self.client.decrypt_event(event)
        return event

    async def is_member(self, room_id: str, user_id: str) -> bool:
        room = self.client.rooms.get(room_id)
        return room is not None and user_id in room.users

    async def send_message(self, room_id: str, text: str) -> str:
        content = {
            "msgtype": "m.text",
            "body": text,
            "format": "org.matrix.custom.html",
            "formatted_body": markdown.markdown(text, extensions=["fenced_code", "tables"]),
        }
        return await self._send(room_id, content)

    async def recent_messages(self, room_id: str, limit: int = 500) -> list[HistoryItem]:
        """The room's latest `limit` text messages, oldest first. In memory only."""
        items: list[HistoryItem] = []
        start = self.client.next_batch or ""
        while len(items) < limit:
            resp = await self.client.room_messages(room_id, start=start, limit=100)
            if not isinstance(resp, RoomMessagesResponse) or not resp.chunk:
                break
            for raw in resp.chunk:
                ev = self._plain(raw)
                if isinstance(ev, RoomMessageText):
                    rel = ev.source.get("content", {}).get("m.relates_to") or {}
                    if rel.get("rel_type") == "m.replace":
                        continue
                    root = rel.get("event_id") if rel.get("rel_type") == "m.thread" else None
                    items.append(
                        HistoryItem(ev.event_id, ev.sender, _strip_reply_fallback(ev.body), root)
                    )
            if not resp.end or resp.end == start:
                break
            start = resp.end
        return list(reversed(items[:limit]))

    async def get_message(self, room_id: str, event_id: str) -> HistoryItem | None:
        resp = await self.client.room_get_event(room_id, event_id)
        if not isinstance(resp, RoomGetEventResponse):
            return None
        ev = self._plain(resp.event)
        if not isinstance(ev, RoomMessageText):
            return None
        return HistoryItem(ev.event_id, ev.sender, _strip_reply_fallback(ev.body))

    async def thread_history(self, room_id: str, root: str, limit: int = 100) -> list[HistoryItem]:
        """The thread root plus up to `limit` most recent thread messages, oldest first."""
        replies: list[HistoryItem] = []
        async for raw in self.client.room_get_event_relations(
            room_id, root, rel_type=RelationshipType.thread, limit=limit
        ):
            ev = self._plain(raw)
            if isinstance(ev, RoomMessageText):
                replies.append(HistoryItem(ev.event_id, ev.sender, _strip_reply_fallback(ev.body)))
            if len(replies) >= limit:
                break
        root_item = await self.get_message(room_id, root)
        return ([root_item] if root_item else []) + list(reversed(replies))
