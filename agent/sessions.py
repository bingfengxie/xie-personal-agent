"""Session transcripts.

A session is the transcript of messages and tool calls. Existing sessions are
resumed for follow-up events; sessions that hit a deferred call are saved with
status `waiting` and resumed when the user's answer arrives.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from storage import Database, new_id, to_iso, utcnow

SESSION_STATUSES = ("active", "idle", "waiting", "failed")


@dataclass
class Session:
    id: str
    user_id: str
    status: str
    messages: list[dict[str, Any]]
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: Any) -> "Session":
        return cls(
            id=row["id"],
            user_id=row["user_id"],
            status=row["status"],
            messages=json.loads(row["messages"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


class SessionStore:
    def __init__(self, db: Database):
        self.db = db
        self._init_schema()

    def _init_schema(self) -> None:
        with self.db.connection() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id         TEXT PRIMARY KEY,
                    user_id    TEXT NOT NULL,
                    status     TEXT NOT NULL DEFAULT 'active',
                    messages   TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_sessions_user
                    ON sessions(user_id, updated_at);
                """
            )
            conn.commit()

    def create(self, user_id: str) -> Session:
        session_id = new_id("ses")
        now = to_iso(utcnow())
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO sessions (id, user_id, status, messages, created_at, updated_at) "
                "VALUES (?, ?, 'active', '[]', ?, ?)",
                (session_id, user_id, now, now),
            )
        return Session(
            id=session_id,
            user_id=user_id,
            status="active",
            messages=[],
            created_at=now,
            updated_at=now,
        )

    def get(self, session_id: str) -> Session | None:
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        return Session.from_row(row) if row else None

    def save_messages(
        self,
        session_id: str,
        messages: list[dict[str, Any]],
        status: str | None = None,
    ) -> None:
        if status is not None and status not in SESSION_STATUSES:
            raise ValueError(f"invalid session status: {status}")
        now = to_iso(utcnow())
        with self.db.transaction() as conn:
            if status is None:
                conn.execute(
                    "UPDATE sessions SET messages = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(messages, ensure_ascii=False), now, session_id),
                )
            else:
                conn.execute(
                    "UPDATE sessions SET messages = ?, status = ?, updated_at = ? "
                    "WHERE id = ?",
                    (json.dumps(messages, ensure_ascii=False), status, now, session_id),
                )

    def set_status(self, session_id: str, status: str) -> None:
        if status not in SESSION_STATUSES:
            raise ValueError(f"invalid session status: {status}")
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET status = ?, updated_at = ? WHERE id = ?",
                (status, to_iso(utcnow()), session_id),
            )

    def latest(self, limit: int = 20) -> list[Session]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM sessions ORDER BY updated_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [Session.from_row(row) for row in rows]

    def counts(self) -> dict[str, int]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM sessions GROUP BY status"
            ).fetchall()
        return {row["status"]: row["n"] for row in rows}
