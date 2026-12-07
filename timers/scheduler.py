"""Scheduler: poll due timers and turn them into inbox events."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta

from event_inbox.store import EventStore
from storage import utcnow
from timers.store import Timer, TimerStore

logger = logging.getLogger(__name__)


def next_occurrence(
    fire_at: datetime,
    recurrence_seconds: int,
    now: datetime,
) -> datetime:
    """First recurrence strictly after `now`, skipping missed occurrences."""
    recurrence = max(1, int(recurrence_seconds))
    nxt = fire_at + timedelta(seconds=recurrence)
    if nxt <= now:
        missed = int((now - nxt).total_seconds() // recurrence) + 1
        nxt += timedelta(seconds=missed * recurrence)
    return nxt


class Scheduler(threading.Thread):
    def __init__(
        self,
        store: TimerStore,
        inbox: EventStore,
        wake: threading.Event,
        *,
        interval: float = 1.0,
    ):
        super().__init__(name="timer-scheduler", daemon=True)
        self.store = store
        self.inbox = inbox
        self.wake = wake
        self.interval = interval
        self._stop_event = threading.Event()

    def tick(self, now: datetime | None = None) -> int:
        """Fire every due timer once. Returns the number of timers handled."""
        now = now or utcnow()
        handled = 0
        for timer in self.store.due(now):
            self._fire(timer, now)
            handled += 1
        return handled

    def _fire(self, timer: Timer, now: datetime) -> None:
        # Append first with a deterministic dedupe key. If the process dies
        # before marking/advancing the timer, the retry cannot double-fire.
        self.inbox.append(
            user_id=timer.user_id,
            type="timer",
            payload={
                "timer_id": timer.id,
                "kind": timer.kind,
                **timer.payload,
            },
            dedupe_key=f"timer:{timer.id}:{timer.fire_at}",
            session_id=timer.session_id,
        )
        self.wake.set()

        if timer.kind == "followup":
            self.store.mark_done(timer.id)
        else:
            assert timer.recurrence_seconds is not None
            self.store.advance(
                timer.id,
                next_occurrence(timer.fire_at_dt(), timer.recurrence_seconds, now),
            )

    def run(self) -> None:
        while not self._stop_event.wait(self.interval):
            try:
                self.tick()
            except Exception:
                logger.exception("scheduler tick failed")

    def stop(self) -> None:
        self._stop_event.set()
        if self.is_alive():
            self.join(timeout=5)
