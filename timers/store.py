"""Durable timer store.

Timers are deliberately separate from the inbox: the inbox holds events that
are ready to work on, while this table holds future wake-ups. Two kinds are
supported:

- follow-up: a one-shot deadline the agent sets for itself;
- schedule: a recurring task with a fixed cadence.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from storage import Database, from_iso, new_id, to_iso, utcnow

TIMER_KINDS = ("followup", "schedule")


@dataclass
class Timer:
    id: str
    user_id: str
    kind: str
    fire_at: str
    recurrence_seconds: int | None
    payload: dict[str, Any]
    session_id: str | None
    status: str
    created_at: str

    @classmethod
    def from_row(cls, row: Any) -> "Timer":
        return cls(
            id=row["id"],
            user_id=row["user_id"],
            kind=row["kind"],
            fire_at=row["fire_at"],
            recurrence_seconds=row["recurrence_seconds"],
            payload=json.loads(row["payload"]),
            session_id=row["session_id"],
            status=row["status"],
            created_at=row["created_at"],
        )

    def fire_at_dt(self) -> datetime:
        return from_iso(self.fire_at)


class TimerStore:
    def __init__(self, db: Database):
        self.db = db
        self._init_schema()

    def _init_schema(self) -> None:
        with self.db.connection() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS timers (
                    id                 TEXT PRIMARY KEY,
                    user_id            TEXT NOT NULL,
                    kind               TEXT NOT NULL,
                    fire_at            TEXT NOT NULL,
                    recurrence_seconds INTEGER,
                    payload            TEXT NOT NULL,
                    session_id         TEXT,
                    status             TEXT NOT NULL DEFAULT 'active',
                    created_at         TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_timers_due
                    ON timers(status, fire_at);
                """
            )
            conn.commit()

    def add(
        self,
        *,
        user_id: str,
        kind: str,
        fire_at: datetime,
        recurrence_seconds: int | None = None,
        payload: dict[str, Any] | None = None,
        session_id: str | None = None,
    ) -> Timer:
        if kind not in TIMER_KINDS:
            raise ValueError(f"kind must be one of {TIMER_KINDS}")
        if kind == "schedule":
            if recurrence_seconds is None or int(recurrence_seconds) <= 0:
                raise ValueError("schedule timers require recurrence_seconds > 0")
            recurrence_seconds = int(recurrence_seconds)
        else:
            recurrence_seconds = None

        timer_id = new_id("tmr")
        created_at = to_iso(utcnow())
        fire_at_iso = to_iso(fire_at)
        payload_json = json.dumps(payload or {}, ensure_ascii=False)

        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO timers
                    (id, user_id, kind, fire_at, recurrence_seconds, payload,
                     session_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    timer_id,
                    user_id,
                    kind,
                    fire_at_iso,
                    recurrence_seconds,
                    payload_json,
                    session_id,
                    created_at,
                ),
            )
        return Timer(
            id=timer_id,
            user_id=user_id,
            kind=kind,
            fire_at=fire_at_iso,
            recurrence_seconds=recurrence_seconds,
            payload=payload or {},
            session_id=session_id,
            status="active",
            created_at=created_at,
        )

    def due(self, now: datetime | None = None) -> list[Timer]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM timers WHERE status = 'active' AND fire_at <= ? "
                "ORDER BY fire_at, rowid",
                (to_iso(now or utcnow()),),
            ).fetchall()
        return [Timer.from_row(row) for row in rows]

    def get(self, timer_id: str) -> Timer | None:
        with self.db.connection() as conn:
            row = conn.execute("SELECT * FROM timers WHERE id = ?", (timer_id,)).fetchone()
        return Timer.from_row(row) if row else None

    def mark_done(self, timer_id: str) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE timers SET status = 'done' WHERE id = ?", (timer_id,)
            )

    def advance(self, timer_id: str, next_fire_at: datetime) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE timers SET fire_at = ? WHERE id = ?",
                (to_iso(next_fire_at), timer_id),
            )

    def cancel(self, timer_id: str, *, user_id: str | None = None) -> bool:
        with self.db.transaction() as conn:
            if user_id is None:
                cursor = conn.execute(
                    "UPDATE timers SET status = 'cancelled' WHERE id = ?", (timer_id,)
                )
            else:
                cursor = conn.execute(
                    "UPDATE timers SET status = 'cancelled' WHERE id = ? AND user_id = ?",
                    (timer_id, user_id),
                )
            return cursor.rowcount > 0

    def list_active(self, user_id: str | None = None) -> list[Timer]:
        with self.db.connection() as conn:
            if user_id is None:
                rows = conn.execute(
                    "SELECT * FROM timers WHERE status = 'active' ORDER BY fire_at"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM timers WHERE status = 'active' AND user_id = ? "
                    "ORDER BY fire_at",
                    (user_id,),
                ).fetchall()
        return [Timer.from_row(row) for row in rows]

    def counts(self) -> dict[str, int]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM timers GROUP BY status"
            ).fetchall()
        return {row["status"]: row["n"] for row in rows}
