"""Start the real background threads and drive them through HTTP."""

from __future__ import annotations

import json
import time
import urllib.request

from tests.fakes import make_runtime, text_response, tool_response


def post(url: str, body: dict) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


def wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_full_threaded_cycle_over_http(tmp_path):
    runtime, _llm, sender = make_runtime(
        tmp_path,
        [
            tool_response("send_message", {"text": "收到，我来处理。"}),
            text_response("done"),
        ],
    )
    runtime.start()
    try:
        assert runtime.server is not None
        base = f"http://127.0.0.1:{runtime.server.port}"

        with urllib.request.urlopen(base + "/health", timeout=5) as response:
            assert json.loads(response.read().decode("utf-8")) == {"ok": True}

        result = post(
            base + "/events",
            {"user_id": "alice", "text": "帮我处理一下这个请求"},
        )
        assert result["duplicate"] is False

        assert wait_for(lambda: len(sender.messages) == 1), "message was not delivered"
        assert sender.messages[0].text == "收到，我来处理。"
        assert runtime.inbox.counts().get("done") == 1
    finally:
        runtime.stop()
