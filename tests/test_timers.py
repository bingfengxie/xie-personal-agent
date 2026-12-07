from __future__ import annotations

import threading
from datetime import timedelta

from event_inbox.store import EventStore
from storage import Database, utcnow
from timers.scheduler import Scheduler, next_occurrence
from timers.store import TimerStore


def make_parts(tmp_path):
    db = Database(tmp_path / "agent.db")
    return TimerStore(db), EventStore(db), threading.Event()


def test_followup_fires_once(tmp_path):
    timers, inbox, wake = make_parts(tmp_path)
    now = utcnow()
    timer = timers.add(
        user_id="alice",
        kind="followup",
        fire_at=now - timedelta(seconds=1),
        payload={"wake_message": "check on the reply"},
    )
    scheduler = Scheduler(timers, inbox, wake, interval=0.01)

    assert scheduler.tick(now) == 1
    events = inbox.latest(10)
    assert len(events) == 1
    assert events[0].type == "timer"
    assert events[0].payload["wake_message"] == "check on the reply"
    assert timers.get(timer.id).status == "done"
    assert wake.is_set()

    assert scheduler.tick(now) == 0
    assert len(inbox.latest(10)) == 1


def test_schedule_advances_and_dedupes(tmp_path):
    timers, inbox, wake = make_parts(tmp_path)
    now = utcnow()
    timer = timers.add(
        user_id="alice",
        kind="schedule",
        fire_at=now - timedelta(seconds=1),
        recurrence_seconds=60,
        payload={"wake_message": "daily digest"},
    )
    scheduler = Scheduler(timers, inbox, wake, interval=0.01)

    scheduler.tick(now)
    advanced = timers.get(timer.id)
    assert advanced is not None
    assert advanced.status == "active"
    assert advanced.fire_at_dt() > now
    assert len(inbox.latest(10)) == 1

    scheduler.tick(now + timedelta(seconds=30))
    assert len(inbox.latest(10)) == 1

    scheduler.tick(now + timedelta(seconds=61))
    assert len(inbox.latest(10)) == 2


def test_next_occurrence_skips_missed_runs():
    now = utcnow()
    fire_at = now - timedelta(seconds=185)
    nxt = next_occurrence(fire_at, 60, now)
    assert nxt > now
    assert (nxt - now).total_seconds() <= 60
