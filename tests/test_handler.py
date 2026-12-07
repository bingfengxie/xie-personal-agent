from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

from agent.sessions import SessionStore
from event_inbox.handler import EventInboxServer
from event_inbox.store import EventStore
from storage import Database


def post(url: str, body: dict) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


def test_http_handler_accepts_events_and_replies(tmp_path):
    db = Database(tmp_path / "agent.db")
    inbox = EventStore(db)
    sessions = SessionStore(db)
    session = sessions.create("alice")
    wake = threading.Event()

    def lookup(session_id: str) -> str | None:
        found = sessions.get(session_id)
        return found.user_id if found else None

    server = EventInboxServer(inbox, wake, lookup, host="127.0.0.1", port=0)
    server.start()
    try:
        base = f"http://127.0.0.1:{server.port}"

        first = post(
            base + "/events",
            {
                "user_id": "alice",
                "type": "user_message",
                "text": "hello",
                "dedupe_key": "k-1",
            },
        )
        assert first["duplicate"] is False
        assert wake.is_set()

        duplicate = post(
            base + "/events",
            {
                "user_id": "alice",
                "type": "user_message",
                "text": "hello again",
                "dedupe_key": "k-1",
            },
        )
        assert duplicate["duplicate"] is True
        assert duplicate["id"] == first["id"]

        # No dedupe_key: identical content inside the default window is still
        # treated as a double submit.
        same_first = post(base + "/events", {"user_id": "alice", "text": "same"})
        same_again = post(base + "/events", {"user_id": "alice", "text": "same"})
        assert same_again["duplicate"] is True
        assert same_again["id"] == same_first["id"]

        reply = post(
            base + "/reply",
            {"session_id": session.id, "text": "9点", "approved": True},
        )
        assert reply["duplicate"] is False

        events = inbox.latest(10)
        assert {event.type for event in events} == {"user_message", "user_reply"}
        reply_event = next(event for event in events if event.type == "user_reply")
        assert reply_event.payload == {"text": "9点", "approved": True}
        assert reply_event.session_id == session.id

        with urllib.request.urlopen(base + "/health", timeout=5) as response:
            assert json.loads(response.read().decode("utf-8")) == {"ok": True}
    finally:
        server.stop()


def test_http_handler_rejects_bad_input(tmp_path):
    db = Database(tmp_path / "agent.db")
    inbox = EventStore(db)
    server = EventInboxServer(inbox, threading.Event(), lambda _: None, port=0)
    server.start()
    try:
        base = f"http://127.0.0.1:{server.port}"
        try:
            post(base + "/events", {"user_id": "../evil", "text": "hi"})
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
        else:
            raise AssertionError("invalid user_id should be rejected")

        try:
            post(base + "/reply", {"session_id": "missing", "text": "hi"})
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
        else:
            raise AssertionError("unknown session should be rejected")
    finally:
        server.stop()
