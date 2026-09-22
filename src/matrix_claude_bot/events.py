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
    is_dm: bool = False


@dataclass(frozen=True)
class Reaction:
    room_id: str
    event_id: str
    sender: str
    relates_to: str
    key: str
    encrypted: bool = False
    verified: bool = False


@dataclass(frozen=True)
class Invite:
    room_id: str
    inviter: str


Event = Message | Reaction | Invite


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
    backfill: bool = False


Action = Reply | JoinRoom | RejectInvite | RunAgent
