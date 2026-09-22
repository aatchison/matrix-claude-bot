"""Persistent bot state in SQLite."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Kind = Literal["user", "room"]
ProposalAction = Literal["allow", "deny"]


def thread_key(room_id: str, root_event_id: str) -> str:
    return f"{room_id}|{root_event_id}"


@dataclass(frozen=True)
class Proposal:
    event_id: str
    room_id: str
    thread_root: str
    action: ProposalAction
    kind: Kind
    target: str
    created_at: float


_SCHEMA = """
CREATE TABLE IF NOT EXISTS allowlist (kind TEXT NOT NULL, target TEXT NOT NULL,
    PRIMARY KEY (kind, target));
CREATE TABLE IF NOT EXISTS sessions (thread_key TEXT PRIMARY KEY, session_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS follows (thread_key TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS proposals (event_id TEXT PRIMARY KEY, room_id TEXT NOT NULL,
    thread_root TEXT NOT NULL, action TEXT NOT NULL, kind TEXT NOT NULL,
    target TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS processed (event_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS dms (room_id TEXT PRIMARY KEY);
"""


class State:
    def __init__(self, path: Path | str) -> None:
        self._db = sqlite3.connect(str(path), isolation_level=None)
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        self._db.close()

    def _changed(self, sql: str, params: tuple) -> bool:
        return self._db.execute(sql, params).rowcount > 0

    def allow(self, kind: Kind, target: str) -> bool:
        return self._changed(
            "INSERT OR IGNORE INTO allowlist (kind, target) VALUES (?, ?)", (kind, target)
        )

    def deny(self, kind: Kind, target: str) -> bool:
        return self._changed("DELETE FROM allowlist WHERE kind = ? AND target = ?", (kind, target))

    def is_allowed(self, kind: Kind, target: str) -> bool:
        row = self._db.execute(
            "SELECT 1 FROM allowlist WHERE kind = ? AND target = ?", (kind, target)
        ).fetchone()
        return row is not None

    def allowlist(self) -> dict[Kind, list[str]]:
        result: dict[Kind, list[str]] = {"user": [], "room": []}
        for kind, target in self._db.execute(
            "SELECT kind, target FROM allowlist ORDER BY kind, target"
        ):
            result[kind].append(target)
        return result

    def get_session(self, thread_key: str) -> str | None:
        row = self._db.execute(
            "SELECT session_id FROM sessions WHERE thread_key = ?", (thread_key,)
        ).fetchone()
        return row[0] if row else None

    def set_session(self, thread_key: str, session_id: str) -> None:
        self._db.execute(
            "INSERT INTO sessions (thread_key, session_id) VALUES (?, ?) "
            "ON CONFLICT(thread_key) DO UPDATE SET session_id = excluded.session_id",
            (thread_key, session_id),
        )

    def follow(self, thread_key: str) -> None:
        self._db.execute("INSERT OR IGNORE INTO follows (thread_key) VALUES (?)", (thread_key,))

    def unfollow(self, thread_key: str) -> bool:
        return self._changed("DELETE FROM follows WHERE thread_key = ?", (thread_key,))

    def is_followed(self, thread_key: str) -> bool:
        row = self._db.execute(
            "SELECT 1 FROM follows WHERE thread_key = ?", (thread_key,)
        ).fetchone()
        return row is not None

    def add_proposal(self, p: Proposal) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO proposals VALUES (?, ?, ?, ?, ?, ?, ?)",
            (p.event_id, p.room_id, p.thread_root, p.action, p.kind, p.target, p.created_at),
        )

    def pending_proposals(self, now: float, ttl_s: int) -> list[Proposal]:
        rows = self._db.execute(
            "SELECT * FROM proposals WHERE created_at > ? ORDER BY created_at", (now - ttl_s,)
        ).fetchall()
        return [Proposal(*row) for row in rows]

    def pending_in_thread(
        self, room_id: str, thread_root: str, now: float, ttl_s: int
    ) -> list[Proposal]:
        rows = self._db.execute(
            "SELECT * FROM proposals WHERE room_id = ? AND thread_root = ? AND created_at > ? "
            "ORDER BY created_at",
            (room_id, thread_root, now - ttl_s),
        ).fetchall()
        return [Proposal(*row) for row in rows]

    def take_proposal(self, event_id: str, now: float, ttl_s: int) -> Proposal | None:
        row = self._db.execute("SELECT * FROM proposals WHERE event_id = ?", (event_id,)).fetchone()
        if row is None:
            return None
        self._db.execute("DELETE FROM proposals WHERE event_id = ?", (event_id,))
        proposal = Proposal(*row)
        if now - proposal.created_at > ttl_s:
            return None
        return proposal

    def set_dm(self, room_id: str) -> None:
        self._db.execute("INSERT OR IGNORE INTO dms (room_id) VALUES (?)", (room_id,))

    def is_dm(self, room_id: str) -> bool:
        return (
            self._db.execute("SELECT 1 FROM dms WHERE room_id = ?", (room_id,)).fetchone()
            is not None
        )

    def mark_processed(self, event_id: str) -> bool:
        return self._changed("INSERT OR IGNORE INTO processed (event_id) VALUES (?)", (event_id,))
