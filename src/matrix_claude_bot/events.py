"""Transport-neutral events the router consumes and actions it returns."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Message:
    room_id: str
    event_id: str
    sender: str
    body: str
    thread_root: str | None = None
    mentions: tuple[str, ...] = ()
    encrypted: bool = False
    verified: bool = False
    reply_to: str | None = None


@dataclass(frozen=True)
class HistoryItem:
    event_id: str
    sender: str
    body: str
    thread_root: str | None = None


@dataclass(frozen=True)
class Invite:
    room_id: str
    inviter: str
    is_direct: bool = False


Event = Message | Invite


@dataclass(frozen=True)
class Reply:
    room_id: str
    thread_root: str
    text: str


@dataclass(frozen=True)
class JoinRoom:
    room_id: str


@dataclass(frozen=True)
class RejectInvite:
    room_id: str


@dataclass(frozen=True)
class RunAgent:
    room_id: str
    thread_root: str
    sender: str
    body: str
    superuser: bool
    event_id: str = ""
    reply_to: str | None = None


@dataclass(frozen=True)
class RunReview:
    room_id: str
    thread_root: str
    sender: str
    owner: str
    repo: str
    number: int
    superuser: bool


@dataclass(frozen=True)
class PublishReview:
    room_id: str
    thread_root: str


Action = Reply | JoinRoom | RejectInvite | RunAgent | RunReview | PublishReview
