"""The single worker that turns pending inbox events into agent runs."""

from __future__ import annotations

import logging
import threading
import traceback
from typing import Protocol

from event_inbox.store import Event, EventStore

logger = logging.getLogger(__name__)


class RunProcessor(Protocol):
    def process(self, events: list[Event]) -> None:
        """Run the agent for a batch of events. Raise to trigger a retry."""


class EventWorker(threading.Thread):
    def __init__(
        self,
        store: EventStore,
        processor: RunProcessor,
        wake: threading.Event,
        *,
        poll_interval: float = 1.0,
        batch_size: int = 10,
        max_attempts: int = 3,
    ):
        super().__init__(name="event-worker", daemon=True)
        self.store = store
        self.processor = processor
        self.wake = wake
        self.poll_interval = poll_interval
        self.batch_size = batch_size
        self.max_attempts = max_attempts
        self._stop_event = threading.Event()

    @staticmethod
    def group_by_session(events: list[Event]) -> list[list[Event]]:
        """Batch events for the same session; all new-session events merge.

        A reply with a session id resumes that session. Events without a
        session id are folded into one new run, so several messages sent in a
        row produce a single reply.
        """
        groups: dict[str | None, list[Event]] = {}
        order: list[str | None] = []
        for event in events:
            key = event.session_id
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append(event)
        return [groups[key] for key in order]

    def run(self) -> None:
        reset = self.store.reset_stale()
        if reset:
            logger.warning("reset %s stale running event(s) from a previous worker", reset)

        while not self._stop_event.is_set():
            events = self.store.claim_batch(self.worker_id, self.batch_size)
            if not events:
                self.wake.wait(self.poll_interval)
                self.wake.clear()
                continue

            for group in self.group_by_session(events):
                ids = [event.id for event in group]
                try:
                    self.processor.process(group)
                except Exception:
                    logger.exception("run failed for events %s", ids)
                    self.store.mark_failed(
                        ids, traceback.format_exc(), self.max_attempts
                    )
                else:
                    self.store.mark_done(ids)

    @property
    def worker_id(self) -> str:
        return f"{self.name}-{id(self):x}"

    def stop(self) -> None:
        self._stop_event.set()
        self.wake.set()
        if self.is_alive():
            self.join(timeout=10)
