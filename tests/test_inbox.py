from __future__ import annotations

from datetime import timedelta

from event_inbox.store import EventStore
from storage import Database, utcnow


def make_store(tmp_path) -> EventStore:
    return EventStore(Database(tmp_path / "agent.db"))


def test_dedupe_returns_existing_event(tmp_path):
    store = make_store(tmp_path)
    first, duplicate = store.append(
        user_id="alice", type="webhook", payload={"n": 1}, dedupe_key="msg-1"
    )
    second, duplicate_again = store.append(
        user_id="alice", type="webhook", payload={"n": 2}, dedupe_key="msg-1"
    )

    assert duplicate is False
    assert duplicate_again is True
    assert second.id == first.id
    assert second.payload == {"n": 1}


def test_identical_content_is_deduped_within_the_window(tmp_path):
    store = make_store(tmp_path)
    t0 = utcnow()

    first, duplicate = store.append(
        user_id="alice", type="user_message", payload={"text": "喝水"}, now=t0
    )
    again, duplicate_again = store.append(
        user_id="alice",
        type="user_message",
        payload={"text": "喝水"},
        now=t0 + timedelta(seconds=10),
    )
    assert duplicate is False
    assert duplicate_again is True
    assert again.id == first.id

    later, duplicate_later = store.append(
        user_id="alice",
        type="user_message",
        payload={"text": "喝水"},
        now=t0 + timedelta(seconds=61),
    )
    assert duplicate_later is False
    assert later.id != first.id

    other_session, duplicate_other = store.append(
        user_id="alice",
        type="user_message",
        payload={"text": "喝水"},
        session_id="ses_other",
        now=t0 + timedelta(seconds=2),
    )
    assert duplicate_other is False
    assert other_session.id != first.id


def test_failed_events_do_not_block_a_retry(tmp_path):
    store = make_store(tmp_path)
    t0 = utcnow()
    first, _ = store.append(
        user_id="alice", type="user_message", payload={"text": "重试"}, now=t0
    )
    with store.db.transaction() as conn:
        conn.execute("UPDATE events SET status = 'failed' WHERE id = ?", (first.id,))

    second, duplicate = store.append(
        user_id="alice",
        type="user_message",
        payload={"text": "重试"},
        now=t0 + timedelta(seconds=1),
    )
    assert duplicate is False
    assert second.id != first.id


def test_attach_session_links_events(tmp_path):
    store = make_store(tmp_path)
    event, _ = store.append(
        user_id="alice", type="user_message", payload={"text": "hi"}
    )
    store.attach_session([event.id], "ses_1")
    assert store.get(event.id).session_id == "ses_1"


def test_claim_batch_is_atomic_and_per_user(tmp_path):
    store = make_store(tmp_path)
    for i in range(3):
        store.append(user_id="alice", type="user_message", payload={"text": str(i)})
    for i in range(2):
        store.append(user_id="bob", type="user_message", payload={"text": str(i)})

    claimed = store.claim_batch("worker-1", limit=2)
    assert len(claimed) == 2
    assert {event.user_id for event in claimed} == {"alice"}
    assert all(event.status == "running" for event in claimed)

    second = store.claim_batch("worker-1", limit=2)
    assert len(second) == 1
    assert second[0].user_id == "alice"

    third = store.claim_batch("worker-1", limit=2)
    assert {event.user_id for event in third} == {"bob"}


def test_failed_event_retries_then_fails(tmp_path):
    store = make_store(tmp_path)
    event, _ = store.append(user_id="alice", type="user_message", payload={})

    claimed = store.claim_batch("worker-1", limit=1)
    store.mark_failed([claimed[0].id], "boom", max_attempts=2)
    assert store.get(event.id).status == "pending"

    claimed = store.claim_batch("worker-1", limit=1)
    assert claimed[0].attempts == 2
    store.mark_failed([claimed[0].id], "boom again", max_attempts=2)
    assert store.get(event.id).status == "failed"


def test_reset_stale_recovers_running_events(tmp_path):
    store = make_store(tmp_path)
    event, _ = store.append(user_id="alice", type="user_message", payload={})
    store.claim_batch("worker-1", limit=1)

    assert store.get(event.id).status == "running"
    assert store.reset_stale() == 1
    assert store.get(event.id).status == "pending"
