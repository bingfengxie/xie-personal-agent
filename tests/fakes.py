"""Test doubles and helpers: no network, no real Claude calls."""

from __future__ import annotations

import itertools
from pathlib import Path
from typing import Any

from config import Settings
from event_inbox.worker import EventWorker
from outbox.store import OutgoingMessage
from runtime import AgentRuntime

_tool_counter = itertools.count(1)


class ScriptedLLM:
    """Returns pre-scripted responses and records every request."""

    def __init__(self, responses: list[dict[str, Any]]):
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []

    def __call__(self, **params: Any) -> dict[str, Any]:
        self.requests.append(params)
        if not self.responses:
            raise AssertionError("ScriptedLLM ran out of responses")
        return self.responses.pop(0)


class CollectingSender:
    def __init__(self) -> None:
        self.messages: list[OutgoingMessage] = []

    def send(self, message: OutgoingMessage) -> None:
        self.messages.append(message)


def usage() -> dict[str, int]:
    return {
        "input_tokens": 100,
        "output_tokens": 10,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }


def text_response(text: str) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "usage": usage(),
    }


def tool_response(
    name: str, tool_input: dict[str, Any], tool_id: str | None = None
) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "tool_use",
                "id": tool_id or f"toolu_{next(_tool_counter)}",
                "name": name,
                "input": tool_input,
            }
        ],
        "stop_reason": "tool_use",
        "usage": usage(),
    }


def parallel_tool_response(
    calls: list[tuple[str, dict[str, Any]]],
) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "tool_use",
                "id": f"toolu_{next(_tool_counter)}",
                "name": name,
                "input": tool_input,
            }
            for name, tool_input in calls
        ],
        "stop_reason": "tool_use",
        "usage": usage(),
    }


def make_runtime(
    tmp_path: Path,
    responses: list[dict[str, Any]],
    sender: CollectingSender | None = None,
) -> tuple[AgentRuntime, ScriptedLLM, CollectingSender]:
    sender = sender or CollectingSender()
    llm = ScriptedLLM(responses)
    settings = Settings(
        data_dir=tmp_path,
        port=0,
        worker_poll_seconds=0.01,
        scheduler_interval_seconds=0.01,
        dispatcher_interval_seconds=0.01,
    )
    runtime = AgentRuntime(settings, llm=llm, sender=sender)
    return runtime, llm, sender


def process_pending(runtime: AgentRuntime, limit: int = 10) -> int:
    events = runtime.inbox.claim_batch("test-worker", limit)
    if not events:
        return 0
    assert runtime.processor is not None
    for group in EventWorker.group_by_session(events):
        runtime.processor.process(group)
    runtime.inbox.mark_done([event.id for event in events])
    return len(events)
