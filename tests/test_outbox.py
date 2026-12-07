from __future__ import annotations

from datetime import timedelta

from outbox.dispatcher import Dispatcher
from outbox.store import OutboxStore
from storage import Database, utcnow
from tests.fakes import CollectingSender


class FailingSender:
    def __init__(self) -> None:
        self.calls = 0

    def send(self, message) -> None:
        self.calls += 1
        raise RuntimeError("transport down")


def make_store(tmp_path) -> OutboxStore:
    return OutboxStore(Database(tmp_path / "agent.db"))


def test_dispatcher_delivers_and_marks_sent(tmp_path):
    store = make_store(tmp_path)
    sender = CollectingSender()
    dispatcher = Dispatcher(store, sender)
    message = store.enqueue(user_id="alice", text="hello")

    assert dispatcher.dispatch_once() == 1
    assert [item.id for item in sender.messages] == [message.id]
    delivered = store.get(message.id)
    assert delivered is not None
    assert delivered.status == "sent"
    assert delivered.sent_at is not None


def test_failed_delivery_backs_off_then_fails(tmp_path):
    store = make_store(tmp_path)
    sender = FailingSender()
    dispatcher = Dispatcher(store, sender, max_attempts=3)
    message = store.enqueue(user_id="alice", text="hello")

    dispatcher.dispatch_once()
    first = store.get(message.id)
    assert first is not None
    assert first.status == "pending"
    assert first.attempts == 1

    dispatcher.dispatch_once(utcnow() + timedelta(seconds=10))
    second = store.get(message.id)
    assert second is not None
    assert second.attempts == 2

    dispatcher.dispatch_once(utcnow() + timedelta(seconds=30))
    third = store.get(message.id)
    assert third is not None
    assert third.status == "failed"
    assert third.attempts == 3
    assert sender.calls == 3


def test_pacing_spreads_messages_per_user(tmp_path):
    store = make_store(tmp_path)
    sender = CollectingSender()
    dispatcher = Dispatcher(store, sender, pace_seconds=10)
    t0 = utcnow()
    store.enqueue(user_id="alice", text="one")
    store.enqueue(user_id="alice", text="two")

    assert dispatcher.dispatch_once(t0) == 1
    assert dispatcher.dispatch_once(t0 + timedelta(seconds=1)) == 0
    assert dispatcher.dispatch_once(t0 + timedelta(seconds=11)) == 1
    assert {message.text for message in sender.messages} == {"one", "two"}


def test_reset_stale_sending_messages(tmp_path):
    store = make_store(tmp_path)
    message = store.enqueue(user_id="alice", text="hello")
    store.claim_batch(limit=1)
    assert store.get(message.id).status == "sending"

    assert store.reset_stale() == 1
    assert store.get(message.id).status == "pending"
