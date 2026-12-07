"""Durable event inbox.

Every trigger (user message, webhook, timer) is appended here first. A single
worker claims pending events, processes them as one run, and marks them done.
The inbox is the source of truth: a worker that dies mid-run leaves events in
`running`, and the next worker resets and retries them.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from storage import Database, new_id, to_iso, utcnow


@dataclass
class Event:
    id: str
    user_id: str
    type: str
    payload: dict[str, Any]
    dedupe_key: str | None
    fingerprint: str | None
    session_id: str | None
    status: str
    attempts: int
    created_at: str
    claimed_at: str | None
    claimed_by: str | None
    error: str | None

    @classmethod
    def from_row(cls, row: Any) -> "Event":
        return cls(
            id=row["id"],
            user_id=row["user_id"],
            type=row["type"],
            payload=json.loads(row["payload"]),
            dedupe_key=row["dedupe_key"],
            fingerprint=row["fingerprint"],
            session_id=row["session_id"],
            status=row["status"],
            attempts=row["attempts"],
            created_at=row["created_at"],
            claimed_at=row["claimed_at"],
            claimed_by=row["claimed_by"],
            error=row["error"],
        )


class EventStore:
    def __init__(self, db: Database, *, dedupe_window_seconds: float = 60.0):
        self.db = db
        self.dedupe_window_seconds = max(0.0, float(dedupe_window_seconds))
        self._init_schema()

    def _init_schema(self) -> None:
        with self.db.connection() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id          TEXT PRIMARY KEY,
                    user_id     TEXT NOT NULL,
                    type        TEXT NOT NULL,
                    payload     TEXT NOT NULL,
                    dedupe_key  TEXT,
                    fingerprint TEXT,
                    session_id  TEXT,
                    status      TEXT NOT NULL DEFAULT 'pending',
                    attempts    INTEGER NOT NULL DEFAULT 0,
                    created_at  TEXT NOT NULL,
                    claimed_at  TEXT,
                    claimed_by  TEXT,
                    error       TEXT
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_events_dedupe
                    ON events(user_id, dedupe_key)
                    WHERE dedupe_key IS NOT NULL;

                CREATE INDEX IF NOT EXISTS idx_events_pending
                    ON events(status, created_at);

                CREATE INDEX IF NOT EXISTS idx_events_session
                    ON events(session_id);
                """
            )

            # Migrate databases created before content-fingerprint dedupe.
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(events)")}
            if "fingerprint" not in columns:
                conn.execute("ALTER TABLE events ADD COLUMN fingerprint TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_fingerprint "
                "ON events(user_id, fingerprint, created_at)"
            )
            conn.commit()

    def append(
        self,
        *,
        user_id: str,
        type: str,
        payload: dict[str, Any] | None = None,
        dedupe_key: str | None = None,
        session_id: str | None = None,
        now: datetime | None = None,
    ) -> tuple[Event, bool]:
        """Append an event. Returns (event, duplicate).

        Two dedupe layers:

        - an explicit ``dedupe_key`` from the source (webhook id, timer id);
        - when no key is supplied, an automatic content fingerprint within
          ``dedupe_window_seconds``. This collapses double-clicks and network
          retries without permanently blocking a message the user sends again
          later. Failed events are ignored so the user can retry after an error.
        """
        if not type:
            raise ValueError("event type is required")
        now = now or utcnow()
        event_id = new_id("evt")
        created_at = to_iso(now)
        payload = payload or {}
        payload_json = json.dumps(payload, ensure_ascii=False)
        fingerprint = _fingerprint(type, payload, session_id)

        with self.db.transaction() as conn:
            if dedupe_key is None and self.dedupe_window_seconds > 0:
                cutoff = to_iso(now - timedelta(seconds=self.dedupe_window_seconds))
                row = conn.execute(
                    "SELECT * FROM events "
                    "WHERE user_id = ? AND fingerprint = ? AND created_at >= ? "
                    "AND status != 'failed' "
                    "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                    (user_id, fingerprint, cutoff),
                ).fetchone()
                if row is not None:
                    return Event.from_row(row), True

            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO events
                    (id, user_id, type, payload, dedupe_key, fingerprint,
                     session_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    user_id,
                    type,
                    payload_json,
                    dedupe_key,
                    fingerprint,
                    session_id,
                    created_at,
                ),
            )
            if cursor.rowcount == 1:
                row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
                return Event.from_row(row), False

            if dedupe_key is None:
                raise RuntimeError("event insert was ignored without a dedupe key")

            row = conn.execute(
                "SELECT * FROM events WHERE user_id = ? AND dedupe_key = ?",
                (user_id, dedupe_key),
            ).fetchone()
            if row is None:
                raise RuntimeError("event insert was ignored but no duplicate was found")
            return Event.from_row(row), True

    def attach_session(self, event_ids: list[str], session_id: str) -> None:
        """Link events to the session created for their first attempt.

        Without this, every retry of a failed new-session run would create
        another empty session.
        """
        if not event_ids:
            return
        placeholders = ",".join("?" for _ in event_ids)
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE events SET session_id = ? WHERE id IN ({placeholders})",
                [session_id, *event_ids],
            )

    def claim_batch(self, worker_id: str, limit: int = 10) -> list[Event]:
        """Claim up to `limit` pending events for one user.

        Only one worker runs at a time, and the claim happens inside an
        IMMEDIATE transaction, so two workers cannot process the same event.
        """
        now = to_iso(utcnow())
        with self.db.transaction() as conn:
            first = conn.execute(
                "SELECT user_id FROM events WHERE status = 'pending' "
                "ORDER BY created_at, rowid LIMIT 1"
            ).fetchone()
            if first is None:
                return []

            rows = conn.execute(
                "SELECT * FROM events WHERE status = 'pending' AND user_id = ? "
                "ORDER BY created_at, rowid LIMIT ?",
                (first["user_id"], max(1, limit)),
            ).fetchall()
            ids = [row["id"] for row in rows]
            placeholders = ",".join("?" for _ in ids)
            conn.execute(
                f"UPDATE events SET status = 'running', attempts = attempts + 1, "
                f"claimed_at = ?, claimed_by = ? WHERE id IN ({placeholders})",
                [now, worker_id, *ids],
            )
            claimed = conn.execute(
                f"SELECT * FROM events WHERE id IN ({placeholders}) "
                f"ORDER BY created_at, rowid",
                ids,
            ).fetchall()
            return [Event.from_row(row) for row in claimed]

    def mark_done(self, event_ids: list[str]) -> None:
        if not event_ids:
            return
        placeholders = ",".join("?" for _ in event_ids)
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE events SET status = 'done', error = NULL "
                f"WHERE id IN ({placeholders})",
                event_ids,
            )

    def mark_failed(self, event_ids: list[str], error: str, max_attempts: int = 3) -> None:
        """Retry an event a few times, then leave it failed for inspection."""
        if not event_ids:
            return
        error = error[-4000:]
        with self.db.transaction() as conn:
            for event_id in event_ids:
                row = conn.execute(
                    "SELECT attempts FROM events WHERE id = ?", (event_id,)
                ).fetchone()
                if row is None:
                    continue
                if row["attempts"] < max_attempts:
                    conn.execute(
                        "UPDATE events SET status = 'pending', claimed_at = NULL, "
                        "claimed_by = NULL, error = ? WHERE id = ?",
                        (error, event_id),
                    )
                else:
                    conn.execute(
                        "UPDATE events SET status = 'failed', error = ? WHERE id = ?",
                        (error, event_id),
                    )

    def reset_stale(self) -> int:
        """Return events stuck in `running` to the queue (worker restart)."""
        with self.db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE events SET status = 'pending', claimed_at = NULL, claimed_by = NULL "
                "WHERE status = 'running'"
            )
            return cursor.rowcount

    def get(self, event_id: str) -> Event | None:
        with self.db.connection() as conn:
            row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        return Event.from_row(row) if row else None

    def latest(self, limit: int = 20) -> list[Event]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM events ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [Event.from_row(row) for row in rows]

    def counts(self) -> dict[str, int]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM events GROUP BY status"
            ).fetchall()
        return {row["status"]: row["n"] for row in rows}


def _fingerprint(
    event_type: str,
    payload: dict[str, Any],
    session_id: str | None,
) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    raw = f"{event_type}\n{session_id or ''}\n{canonical}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
