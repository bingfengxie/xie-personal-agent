"""Durable outbox for messages leaving the agent."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from storage import Database, new_id, to_iso, utcnow

OUTBOX_KINDS = ("message", "approval_request")


@dataclass
class OutgoingMessage:
    id: str
    user_id: str
    session_id: str | None
    kind: str
    text: str
    payload: dict[str, Any]
    status: str
    attempts: int
    created_at: str
    next_attempt_at: str
    sent_at: str | None
    error: str | None

    @classmethod
    def from_row(cls, row: Any) -> "OutgoingMessage":
        return cls(
            id=row["id"],
            user_id=row["user_id"],
            session_id=row["session_id"],
            kind=row["kind"],
            text=row["text"],
            payload=json.loads(row["payload"]),
            status=row["status"],
            attempts=row["attempts"],
            created_at=row["created_at"],
            next_attempt_at=row["next_attempt_at"],
            sent_at=row["sent_at"],
            error=row["error"],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "user_id": self.user_id,
            "session_id": self.session_id,
            "kind": self.kind,
            "text": self.text,
            "payload": self.payload,
            "status": self.status,
            "attempts": self.attempts,
            "created_at": self.created_at,
            "sent_at": self.sent_at,
        }


class OutboxStore:
    def __init__(self, db: Database):
        self.db = db
        self._init_schema()

    def _init_schema(self) -> None:
        with self.db.connection() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS outbox (
                    id              TEXT PRIMARY KEY,
                    user_id         TEXT NOT NULL,
                    session_id      TEXT,
                    kind            TEXT NOT NULL DEFAULT 'message',
                    text            TEXT NOT NULL,
                    payload         TEXT NOT NULL,
                    status          TEXT NOT NULL DEFAULT 'pending',
                    attempts        INTEGER NOT NULL DEFAULT 0,
                    created_at      TEXT NOT NULL,
                    next_attempt_at TEXT NOT NULL,
                    sent_at         TEXT,
                    error           TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_outbox_pending
                    ON outbox(status, next_attempt_at);
                """
            )
            conn.commit()

    def enqueue(
        self,
        *,
        user_id: str,
        text: str,
        session_id: str | None = None,
        kind: str = "message",
        payload: dict[str, Any] | None = None,
    ) -> OutgoingMessage:
        if not text:
            raise ValueError("outbox text is required")
        if kind not in OUTBOX_KINDS:
            raise ValueError(f"kind must be one of {OUTBOX_KINDS}")
        message_id = new_id("out")
        created_at = to_iso(utcnow())
        payload_json = json.dumps(payload or {}, ensure_ascii=False)
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO outbox
                    (id, user_id, session_id, kind, text, payload, created_at,
                     next_attempt_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    message_id,
                    user_id,
                    session_id,
                    kind,
                    text,
                    payload_json,
                    created_at,
                    created_at,
                ),
            )
        return OutgoingMessage(
            id=message_id,
            user_id=user_id,
            session_id=session_id,
            kind=kind,
            text=text,
            payload=payload or {},
            status="pending",
            attempts=0,
            created_at=created_at,
            next_attempt_at=created_at,
            sent_at=None,
            error=None,
        )

    def claim_batch(self, limit: int = 10, now: datetime | None = None) -> list[OutgoingMessage]:
        now_iso = to_iso(now or utcnow())
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM outbox WHERE status = 'pending' AND next_attempt_at <= ? "
                "ORDER BY created_at, rowid LIMIT ?",
                (now_iso, max(1, limit)),
            ).fetchall()
            if not rows:
                return []
            ids = [row["id"] for row in rows]
            placeholders = ",".join("?" for _ in ids)
            conn.execute(
                f"UPDATE outbox SET status = 'sending' WHERE id IN ({placeholders})",
                ids,
            )
            claimed = conn.execute(
                f"SELECT * FROM outbox WHERE id IN ({placeholders}) "
                f"ORDER BY created_at, rowid",
                ids,
            ).fetchall()
            return [OutgoingMessage.from_row(row) for row in claimed]

    def mark_sent(self, message_id: str) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE outbox SET status = 'sent', sent_at = ?, error = NULL "
                "WHERE id = ?",
                (to_iso(utcnow()), message_id),
            )

    def release(self, message_id: str, next_attempt_at: datetime) -> None:
        """Put a message back without counting a delivery attempt (pacing)."""
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE outbox SET status = 'pending', next_attempt_at = ? WHERE id = ?",
                (to_iso(next_attempt_at), message_id),
            )

    def mark_failed(
        self,
        message_id: str,
        error: str,
        *,
        max_attempts: int = 3,
        retry_delay_seconds: float = 5.0,
    ) -> None:
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT attempts FROM outbox WHERE id = ?", (message_id,)
            ).fetchone()
            if row is None:
                return
            attempts = row["attempts"] + 1
            error = error[-4000:]
            if attempts < max_attempts:
                next_at = to_iso(
                    utcnow()
                    + timedelta(seconds=min(60.0, retry_delay_seconds * attempts))
                )
                conn.execute(
                    "UPDATE outbox SET status = 'pending', attempts = ?, "
                    "next_attempt_at = ?, error = ? WHERE id = ?",
                    (attempts, next_at, error, message_id),
                )
            else:
                conn.execute(
                    "UPDATE outbox SET status = 'failed', attempts = ?, error = ? "
                    "WHERE id = ?",
                    (attempts, error, message_id),
                )

    def reset_stale(self) -> int:
        with self.db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE outbox SET status = 'pending' WHERE status = 'sending'"
            )
            return cursor.rowcount

    def get(self, message_id: str) -> OutgoingMessage | None:
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM outbox WHERE id = ?", (message_id,)
            ).fetchone()
        return OutgoingMessage.from_row(row) if row else None

    def latest(
        self, limit: int = 20, user_id: str | None = None
    ) -> list[OutgoingMessage]:
        with self.db.connection() as conn:
            if user_id is None:
                rows = conn.execute(
                    "SELECT * FROM outbox ORDER BY created_at DESC, rowid DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM outbox WHERE user_id = ? "
                    "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                    (user_id, limit),
                ).fetchall()
        return [OutgoingMessage.from_row(row) for row in rows]

    def counts(self) -> dict[str, int]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM outbox GROUP BY status"
            ).fetchall()
        return {row["status"]: row["n"] for row in rows}
