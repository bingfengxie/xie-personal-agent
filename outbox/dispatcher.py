"""Outbox dispatcher.

A background service that delivers pending messages. Keeping delivery in a
separate table lets the agent finish a run even when the transport is down,
and lets us pace messages so the agent does not become noisy.
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

from outbox.store import OutgoingMessage, OutboxStore
from storage import to_iso, utcnow

logger = logging.getLogger(__name__)


class Sender(Protocol):
    def send(self, message: OutgoingMessage) -> None: ...


class LocalSender:
    """Print to the console and append to a JSONL delivery log."""

    def __init__(self, log_path: str | Path | None = None, *, echo: bool = True):
        self.log_path = Path(log_path) if log_path else None
        self.echo = echo
        if self.log_path:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)

    def send(self, message: OutgoingMessage) -> None:
        header = f"[{message.kind}] user={message.user_id} id={message.id}"
        if message.kind == "approval_request":
            header += (
                f" session={message.payload.get('session_id', message.session_id)}"
                f" deferred={message.payload.get('deferred_id', '?')}"
                f" tool={message.payload.get('tool_name', '?')}"
            )
        rendered = f"{header}\n{message.text}"

        if message.kind == "approval_request" and message.session_id:
            rendered += (
                "\n回复: uv run python main.py reply --session "
                f"{message.session_id} --text \"...\" [--approve|--deny]"
            )

        if self.echo:
            print(rendered, flush=True)

        if self.log_path:
            entry = {
                **message.to_dict(),
                "delivered_at": to_iso(utcnow()),
            }
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


class Dispatcher(threading.Thread):
    def __init__(
        self,
        store: OutboxStore,
        sender: Sender,
        *,
        poll_interval: float = 0.5,
        pace_seconds: float = 0.0,
        max_attempts: int = 3,
        batch_size: int = 10,
    ):
        super().__init__(name="outbox-dispatcher", daemon=True)
        self.store = store
        self.sender = sender
        self.poll_interval = poll_interval
        self.pace_seconds = pace_seconds
        self.max_attempts = max_attempts
        self.batch_size = batch_size
        self._last_sent: dict[str, datetime] = {}
        self._stop_event = threading.Event()

    def dispatch_once(self, now: datetime | None = None) -> int:
        """Deliver one batch. Returns the number of successful sends."""
        now = now or utcnow()
        sent = 0
        for message in self.store.claim_batch(self.batch_size, now):
            if self.pace_seconds > 0:
                last = self._last_sent.get(message.user_id)
                if last is not None:
                    allowed_at = last + timedelta(seconds=self.pace_seconds)
                    if now < allowed_at:
                        self.store.release(message.id, allowed_at)
                        continue

            try:
                self.sender.send(message)
            except Exception as exc:
                logger.exception("delivery failed for outbox message %s", message.id)
                self.store.mark_failed(
                    message.id,
                    f"{type(exc).__name__}: {exc}",
                    max_attempts=self.max_attempts,
                )
            else:
                self.store.mark_sent(message.id)
                self._last_sent[message.user_id] = now
                sent += 1
        return sent

    def run(self) -> None:
        reset = self.store.reset_stale()
        if reset:
            logger.warning("reset %s stale sending message(s)", reset)
        while not self._stop_event.wait(self.poll_interval):
            try:
                self.dispatch_once()
            except Exception:
                logger.exception("dispatcher tick failed")

    def stop(self) -> None:
        self._stop_event.set()
        if self.is_alive():
            self.join(timeout=5)
