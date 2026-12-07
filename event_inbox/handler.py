"""HTTP entry point for the event inbox.

The handler does almost no work: validate the shape, append to the durable
list, wake the worker, return 202. Slow verification (for example prompt
injection checks on external content) belongs inside the run, not here.
"""

from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

from event_inbox.store import EventStore
from storage import validate_user_id

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 1_000_000


def _make_handler(
    store: EventStore,
    wake: threading.Event,
    user_lookup: Callable[[str], str | None],
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "PersonalAgentInbox/1.0"

        def log_message(self, fmt: str, *args: object) -> None:
            logger.debug("%s - %s", self.address_string(), fmt % args)

        def _send(self, status: int, body: dict[str, object]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, object]:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError as exc:
                raise ValueError("invalid Content-Length") from exc
            if length <= 0:
                raise ValueError("request body is required")
            if length > MAX_BODY_BYTES:
                raise ValueError("request body is too large")
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("request body must be valid JSON") from exc
            if not isinstance(data, dict):
                raise ValueError("request body must be a JSON object")
            return data

        def do_GET(self) -> None:  # noqa: N802 - stdlib naming
            if self.path.rstrip("/") == "/health":
                self._send(200, {"ok": True})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802 - stdlib naming
            try:
                data = self._read_json()
                path = self.path.rstrip("/")
                if path == "/events":
                    self._post_event(data)
                elif path == "/reply":
                    self._post_reply(data)
                else:
                    self._send(404, {"error": "not found"})
            except ValueError as exc:
                self._send(400, {"error": str(exc)})
            except Exception:
                logger.exception("inbox handler failed")
                self._send(500, {"error": "internal error"})

        def _post_event(self, data: dict[str, object]) -> None:
            user_id = validate_user_id(str(data.get("user_id", "")))
            event_type = str(data.get("type") or "user_message")
            payload = data.get("payload") or {}
            if not isinstance(payload, dict):
                raise ValueError("payload must be a JSON object")
            if "text" in data and "text" not in payload:
                payload = {**payload, "text": str(data["text"])}
            dedupe_key = data.get("dedupe_key")
            session_id = data.get("session_id")
            event, duplicate = store.append(
                user_id=user_id,
                type=event_type,
                payload=payload,
                dedupe_key=str(dedupe_key) if dedupe_key else None,
                session_id=str(session_id) if session_id else None,
            )
            if not duplicate:
                wake.set()
            self._send(202, {"id": event.id, "duplicate": duplicate, "status": event.status})

        def _post_reply(self, data: dict[str, object]) -> None:
            session_id = str(data.get("session_id") or "").strip()
            if not session_id:
                raise ValueError("session_id is required")
            user_id = data.get("user_id")
            if user_id:
                user_id = validate_user_id(str(user_id))
            else:
                user_id = user_lookup(session_id)
                if not user_id:
                    raise ValueError("unknown session_id; pass user_id explicitly")

            payload: dict[str, object] = {"text": str(data.get("text") or "")}
            if "approved" in data:
                if not isinstance(data["approved"], bool):
                    raise ValueError("approved must be a boolean")
                payload["approved"] = data["approved"]
            if data.get("deferred_id"):
                payload["deferred_id"] = str(data["deferred_id"])

            event, duplicate = store.append(
                user_id=user_id,
                type="user_reply",
                payload=payload,
                session_id=session_id,
            )
            if not duplicate:
                wake.set()
            self._send(202, {"id": event.id, "duplicate": duplicate, "status": event.status})

    return Handler


class EventInboxServer:
    """Small background HTTP server. Bind to localhost unless you add auth."""

    def __init__(
        self,
        store: EventStore,
        wake: threading.Event,
        user_lookup: Callable[[str], str | None],
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
    ):
        handler = _make_handler(store, wake, user_lookup)
        self._httpd = ThreadingHTTPServer((host, port), handler)
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="inbox-http",
            daemon=True,
        )

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread.is_alive():
            self._thread.join(timeout=5)
