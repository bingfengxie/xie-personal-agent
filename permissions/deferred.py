"""Deferred tool calls.

When a call needs the user's approval or input, the run ends and the session is
saved mid-call. The user's answer arrives later as an inbox event; the next run
resumes the saved session by injecting a tool_result for this record.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from storage import Database, new_id, to_iso, utcnow


@dataclass
class DeferredCall:
    id: str
    user_id: str
    session_id: str
    tool_use_id: str
    tool_name: str
    tool_input: dict[str, Any]
    reason: str
    status: str
    resolution: dict[str, Any] | None
    created_at: str
    resolved_at: str | None

    @classmethod
    def from_row(cls, row: Any) -> "DeferredCall":
        raw_resolution = row["resolution"]
        return cls(
            id=row["id"],
            user_id=row["user_id"],
            session_id=row["session_id"],
            tool_use_id=row["tool_use_id"],
            tool_name=row["tool_name"],
            tool_input=json.loads(row["tool_input"]),
            reason=row["reason"],
            status=row["status"],
            resolution=json.loads(raw_resolution) if raw_resolution else None,
            created_at=row["created_at"],
            resolved_at=row["resolved_at"],
        )


@dataclass
class DeferredResolution:
    call: DeferredCall
    approved: bool
    text: str = ""


class DeferredCallStore:
    def __init__(self, db: Database):
        self.db = db
        self._init_schema()

    def _init_schema(self) -> None:
        with self.db.connection() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS deferred_calls (
                    id           TEXT PRIMARY KEY,
                    user_id      TEXT NOT NULL,
                    session_id   TEXT NOT NULL,
                    tool_use_id  TEXT NOT NULL,
                    tool_name    TEXT NOT NULL,
                    tool_input   TEXT NOT NULL,
                    reason       TEXT NOT NULL DEFAULT '',
                    status       TEXT NOT NULL DEFAULT 'pending',
                    resolution   TEXT,
                    created_at   TEXT NOT NULL,
                    resolved_at  TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_deferred_session
                    ON deferred_calls(session_id, status);
                """
            )
            conn.commit()

    def create(
        self,
        *,
        user_id: str,
        session_id: str,
        tool_use_id: str,
        tool_name: str,
        tool_input: dict[str, Any],
        reason: str = "",
    ) -> DeferredCall:
        call_id = new_id("dfr")
        created_at = to_iso(utcnow())
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO deferred_calls
                    (id, user_id, session_id, tool_use_id, tool_name,
                     tool_input, reason, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    call_id,
                    user_id,
                    session_id,
                    tool_use_id,
                    tool_name,
                    json.dumps(tool_input, ensure_ascii=False),
                    reason,
                    created_at,
                ),
            )
        return DeferredCall(
            id=call_id,
            user_id=user_id,
            session_id=session_id,
            tool_use_id=tool_use_id,
            tool_name=tool_name,
            tool_input=tool_input,
            reason=reason,
            status="pending",
            resolution=None,
            created_at=created_at,
            resolved_at=None,
        )

    def pending_for_session(self, session_id: str) -> list[DeferredCall]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM deferred_calls WHERE session_id = ? AND status = 'pending' "
                "ORDER BY created_at",
                (session_id,),
            ).fetchall()
        return [DeferredCall.from_row(row) for row in rows]

    def resolve(self, call_id: str, resolution: dict[str, Any]) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE deferred_calls SET status = 'resolved', resolution = ?, "
                "resolved_at = ? WHERE id = ?",
                (json.dumps(resolution, ensure_ascii=False), to_iso(utcnow()), call_id),
            )

    def get(self, call_id: str) -> DeferredCall | None:
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM deferred_calls WHERE id = ?", (call_id,)
            ).fetchone()
        return DeferredCall.from_row(row) if row else None

    def counts(self) -> dict[str, int]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM deferred_calls GROUP BY status"
            ).fetchall()
        return {row["status"]: row["n"] for row in rows}
