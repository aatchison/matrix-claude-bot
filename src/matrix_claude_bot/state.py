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
CREATE TABLE IF NOT EXISTS room_settings (room_id TEXT PRIMARY KEY, profile TEXT, model TEXT);
CREATE TABLE IF NOT EXISTS thread_models (thread_key TEXT PRIMARY KEY, model TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS session_endpoints (thread_key TEXT PRIMARY KEY, endpoint TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS thread_seen (thread_key TEXT PRIMARY KEY, event_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reviews (thread_key TEXT PRIMARY KEY, room_id TEXT NOT NULL,
    thread_root TEXT NOT NULL, owner TEXT NOT NULL, repo TEXT NOT NULL, number INTEGER NOT NULL,
    head_sha TEXT NOT NULL, checkout TEXT NOT NULL, draft_json TEXT, drafted_at REAL);
"""


@dataclass(frozen=True)
class ReviewRow:
    thread_key: str
    room_id: str
    thread_root: str
    owner: str
    repo: str
    number: int
    head_sha: str
    checkout: str
    draft_json: str | None
    drafted_at: float | None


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

    def room_profile(self, room_id: str) -> str | None:
        row = self._db.execute(
            "SELECT profile FROM room_settings WHERE room_id = ?", (room_id,)
        ).fetchone()
        return row[0] if row else None

    def room_model(self, room_id: str) -> str | None:
        row = self._db.execute(
            "SELECT model FROM room_settings WHERE room_id = ?", (room_id,)
        ).fetchone()
        return row[0] if row else None

    def _set_room(self, room_id: str, column: str, value: str | None) -> None:
        self._db.execute("INSERT OR IGNORE INTO room_settings (room_id) VALUES (?)", (room_id,))
        self._db.execute(
            f"UPDATE room_settings SET {column} = ? WHERE room_id = ?", (value, room_id)
        )

    def set_room_profile(self, room_id: str, profile: str | None) -> None:
        self._set_room(room_id, "profile", profile)

    def set_room_model(self, room_id: str, model: str | None) -> None:
        self._set_room(room_id, "model", model)

    def thread_model(self, thread_key: str) -> str | None:
        row = self._db.execute(
            "SELECT model FROM thread_models WHERE thread_key = ?", (thread_key,)
        ).fetchone()
        return row[0] if row else None

    def set_thread_model(self, thread_key: str, model: str | None) -> None:
        if model is None:
            self._db.execute("DELETE FROM thread_models WHERE thread_key = ?", (thread_key,))
            return
        self._db.execute(
            "INSERT INTO thread_models VALUES (?, ?) "
            "ON CONFLICT(thread_key) DO UPDATE SET model = excluded.model",
            (thread_key, model),
        )

    def clear_session(self, thread_key: str) -> None:
        self._db.execute("DELETE FROM sessions WHERE thread_key = ?", (thread_key,))

    def session_endpoint(self, thread_key: str) -> str | None:
        row = self._db.execute(
            "SELECT endpoint FROM session_endpoints WHERE thread_key = ?", (thread_key,)
        ).fetchone()
        return row[0] if row else None

    def set_session_endpoint(self, thread_key: str, endpoint: str) -> None:
        self._db.execute(
            "INSERT INTO session_endpoints VALUES (?, ?) "
            "ON CONFLICT(thread_key) DO UPDATE SET endpoint = excluded.endpoint",
            (thread_key, endpoint),
        )

    def clear_seen(self, thread_key: str) -> None:
        self._db.execute("DELETE FROM thread_seen WHERE thread_key = ?", (thread_key,))

    def get_seen(self, thread_key: str) -> str | None:
        row = self._db.execute(
            "SELECT event_id FROM thread_seen WHERE thread_key = ?", (thread_key,)
        ).fetchone()
        return row[0] if row else None

    def set_seen(self, thread_key: str, event_id: str) -> None:
        self._db.execute(
            "INSERT INTO thread_seen VALUES (?, ?) "
            "ON CONFLICT(thread_key) DO UPDATE SET event_id = excluded.event_id",
            (thread_key, event_id),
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

    def start_review(
        self,
        thread_key: str,
        room_id: str,
        thread_root: str,
        owner: str,
        repo: str,
        number: int,
        head_sha: str,
        checkout: str,
    ) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO reviews VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)",
            (thread_key, room_id, thread_root, owner, repo, number, head_sha, checkout),
        )

    def get_review(self, thread_key: str) -> ReviewRow | None:
        row = self._db.execute(
            "SELECT * FROM reviews WHERE thread_key = ?", (thread_key,)
        ).fetchone()
        return ReviewRow(*row) if row else None

    def is_review_thread(self, thread_key: str) -> bool:
        return self.get_review(thread_key) is not None

    def set_draft(self, thread_key: str, draft_json: str, now: float) -> None:
        self._db.execute(
            "UPDATE reviews SET draft_json = ?, drafted_at = ? WHERE thread_key = ?",
            (draft_json, now, thread_key),
        )

    def pending_draft(self, thread_key: str, now: float, ttl_s: int) -> ReviewRow | None:
        review = self.get_review(thread_key)
        if review is None or review.draft_json is None or review.drafted_at is None:
            return None
        if now - review.drafted_at > ttl_s:
            return None
        return review

    def clear_draft(self, thread_key: str) -> bool:
        return self._changed(
            "UPDATE reviews SET draft_json = NULL, drafted_at = NULL "
            "WHERE thread_key = ? AND draft_json IS NOT NULL",
            (thread_key,),
        )

    def mark_processed(self, event_id: str) -> bool:
        return self._changed("INSERT OR IGNORE INTO processed (event_id) VALUES (?)", (event_id,))
