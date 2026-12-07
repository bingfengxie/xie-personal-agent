"""Shared SQLite helpers and small utilities used by every component.

The always-on agent keeps its durable state in one SQLite database. Each
component owns its own tables and only uses this module for connection
handling, ID generation, and consistent UTC timestamps.
"""

from __future__ import annotations

import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(dt: datetime) -> str:
    """Serialize a datetime as a sortable UTC ISO-8601 string."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def from_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def validate_user_id(user_id: str) -> str:
    """Keep user ids safe to use as directory names."""
    if not isinstance(user_id, str):
        raise ValueError("user_id must be a string")
    user_id = user_id.strip()
    if not user_id or len(user_id) > 64:
        raise ValueError("user_id must be 1-64 characters")
    if not all(ch.isalnum() or ch in "._-" for ch in user_id):
        raise ValueError("user_id may contain only letters, digits, '.', '_' and '-'")
    if user_id in {".", ".."}:
        raise ValueError("invalid user_id")
    return user_id


class Database:
    """Thin SQLite wrapper. One file, many component-owned tables."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """BEGIN IMMEDIATE keeps claim operations atomic across threads."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
