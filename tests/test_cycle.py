"""End-to-end cycle tests with a scripted model (no API key needed)."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from storage import utcnow
from tests.fakes import (
    make_runtime,
    parallel_tool_response,
    process_pending,
    text_response,
    tool_response,
)


def test_user_message_sets_timer_and_timer_fires(tmp_path):
    runtime, llm, sender = make_runtime(
        tmp_path,
        [
            tool_response(
                "set_timer",
                {
                    "kind": "followup",
                    "delay_seconds": 0,
                    "wake_message": "提醒用户喝水",
                    "reason": "用户要求一分钟后提醒",
                },
            ),
            tool_response("send_message", {"text": "好的，已安排提醒。"}),
            text_response("done"),
            tool_response("send_message", {"text": "该喝水了。"}),
            text_response("done"),
        ],
    )

    runtime.post_event(
        user_id="alice", payload={"text": "一分钟后提醒我喝水"}
    )
    assert process_pending(runtime) == 1

    timers = runtime.timers.list_active("alice")
    assert len(timers) == 1
    session_id = timers[0].session_id
    assert session_id is not None
    assert [message.text for message in runtime.outbox.latest(10)] == [
        "好的，已安排提醒。"
    ]

    runtime.scheduler.tick(utcnow() + timedelta(seconds=1))
    assert process_pending(runtime) == 1

    assert runtime.timers.list_active("alice") == []
    texts = {message.text for message in runtime.outbox.latest(10)}
    assert texts == {"好的，已安排提醒。", "该喝水了。"}

    session = runtime.sessions.get(session_id)
    assert session is not None
    assert session.status == "idle"

    # The timer event resumed the original session.
    timer_request = llm.requests[3]
    assert "提醒用户喝水" in json.dumps(timer_request["messages"], ensure_ascii=False)

    assert runtime.dispatcher.dispatch_once() == 2
    assert {message.text for message in sender.messages} == {
        "好的，已安排提醒。",
        "该喝水了。",
    }


def test_ask_user_defers_and_resumes_the_same_session(tmp_path):
    runtime, llm, sender = make_runtime(
        tmp_path,
        [
            tool_response(
                "ask_user",
                {"question": "几点方便？", "options": ["9点", "14点"]},
            ),
            tool_response("send_message", {"text": "已记录：明天9点。"}),
            text_response("done"),
        ],
    )

    runtime.post_event(user_id="alice", payload={"text": "帮我订明天会议室"})
    process_pending(runtime)

    session = runtime.sessions.latest(1)[0]
    assert session.status == "waiting"
    pending = runtime.deferred.pending_for_session(session.id)
    assert len(pending) == 1
    assert pending[0].tool_name == "ask_user"

    requests = runtime.outbox.latest(10)
    assert len(requests) == 1
    assert requests[0].kind == "approval_request"
    assert "几点方便？" in requests[0].text
    assert sender.messages == []  # not delivered yet

    runtime.post_event(
        user_id="alice",
        type="user_reply",
        session_id=session.id,
        payload={"text": "9点"},
    )
    assert process_pending(runtime) == 1

    assert runtime.deferred.pending_for_session(session.id) == []
    session = runtime.sessions.get(session.id)
    assert session is not None
    assert session.status == "idle"
    assert "已记录：明天9点。" in {
        message.text for message in runtime.outbox.latest(10)
    }

    # The resumed model call received the user's answer as a tool_result.
    resumed = llm.requests[1]
    tool_results = [
        block
        for message in resumed["messages"]
        if message["role"] == "user" and isinstance(message["content"], list)
        for block in message["content"]
        if isinstance(block, dict) and block.get("type") == "tool_result"
    ]
    assert any(block["content"] == "9点" for block in tool_results)


def test_instruction_change_requires_approval_and_then_applies(tmp_path):
    runtime, _llm, _sender = make_runtime(
        tmp_path,
        [
            tool_response(
                "memory_write",
                {"section": "instructions", "content": "以后回复都要简短。"},
            ),
            tool_response("send_message", {"text": "记住了。"}),
            text_response("done"),
        ],
    )

    runtime.post_event(user_id="alice", payload={"text": "以后回复我都要简短"})
    process_pending(runtime)

    session = runtime.sessions.latest(1)[0]
    assert session.status == "waiting"
    call = runtime.deferred.pending_for_session(session.id)[0]
    assert call.tool_name == "memory_write"
    assert "以后回复都要简短" not in runtime.memory.read("alice", "instructions")

    runtime.post_event(
        user_id="alice",
        type="user_reply",
        session_id=session.id,
        payload={"approved": True},
    )
    assert process_pending(runtime) == 1

    assert "以后回复都要简短" in runtime.memory.read("alice", "instructions")
    assert runtime.deferred.pending_for_session(session.id) == []
    assert runtime.sessions.get(session.id).status == "idle"


def test_parallel_tool_calls_are_all_executed(tmp_path):
    runtime, llm, _sender = make_runtime(
        tmp_path,
        [
            parallel_tool_response(
                [
                    ("send_message", {"text": "并行回复"}),
                    (
                        "memory_write",
                        {"section": "notes", "name": "parallel", "content": "ok"},
                    ),
                ]
            ),
            text_response("done"),
        ],
    )

    runtime.post_event(user_id="alice", payload={"text": "同时做两件事"})
    process_pending(runtime)

    assert runtime.memory.read("alice", "notes", "parallel.md") == "ok"
    assert "并行回复" in {message.text for message in runtime.outbox.latest(10)}

    second_request = llm.requests[1]
    tool_results = [
        block
        for message in second_request["messages"]
        if message["role"] == "user" and isinstance(message["content"], list)
        for block in message["content"]
        if isinstance(block, dict) and block.get("type") == "tool_result"
    ]
    assert len(tool_results) == 2


def test_deferred_tool_in_a_parallel_batch_is_retried_alone(tmp_path):
    runtime, llm, _sender = make_runtime(
        tmp_path,
        [
            parallel_tool_response(
                [
                    ("send_message", {"text": "先发一条"}),
                    ("ask_user", {"question": "几点？"}),
                ]
            ),
            tool_response("ask_user", {"question": "几点？"}),
        ],
    )

    runtime.post_event(user_id="alice", payload={"text": "并行调用里包含提问"})
    process_pending(runtime)

    # The parallel batch did not pause: the allowed tool ran, the deferred one
    # got an error result, and the model retried it alone.
    texts = {message.text for message in runtime.outbox.latest(10)}
    assert "先发一条" in texts
    session = runtime.sessions.latest(1)[0]
    assert session.status == "waiting"
    assert len(runtime.deferred.pending_for_session(session.id)) == 1

    second_request = llm.requests[1]
    tool_results = [
        block
        for message in second_request["messages"]
        if message["role"] == "user" and isinstance(message["content"], list)
        for block in message["content"]
        if isinstance(block, dict) and block.get("type") == "tool_result"
    ]
    assert any("must be called alone" in str(block.get("content")) for block in tool_results)


def test_failed_new_session_is_reused_on_retry(tmp_path):
    runtime, _llm, _sender = make_runtime(tmp_path, [])
    runtime.post_event(user_id="alice", payload={"text": "会失败"})
    events = runtime.inbox.claim_batch("test-worker", 10)
    assert len(events) == 1

    with pytest.raises(AssertionError):
        runtime.processor.process(events)

    # The first attempt linked the event to its new session, so retries reuse
    # it instead of leaking an empty session per attempt.
    assert runtime.sessions.counts() == {"active": 1}
    linked = runtime.inbox.get(events[0].id)
    assert linked is not None
    assert linked.session_id is not None
    assert runtime.sessions.get(linked.session_id) is not None


def test_crash_after_saving_tool_result_recovers_without_reexecuting(tmp_path):
    runtime, llm, _sender = make_runtime(tmp_path, [text_response("继续。")])
    session = runtime.sessions.create("alice")
    call = runtime.deferred.create(
        user_id="alice",
        session_id=session.id,
        tool_use_id="toolu_recover",
        tool_name="memory_write",
        tool_input={
            "section": "notes",
            "name": "should-not-exist",
            "content": "must not be written twice",
        },
        reason="needs approval",
    )
    runtime.sessions.save_messages(
        session.id,
        [
            {"role": "user", "content": "记住这件事"},
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_recover",
                        "name": "memory_write",
                        "input": call.tool_input,
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_recover",
                        "content": "Wrote notes/should-not-exist.md.",
                    }
                ],
            },
        ],
        status="waiting",
    )

    runtime.post_event(
        user_id="alice",
        type="user_reply",
        session_id=session.id,
        payload={"approved": True},
    )
    assert process_pending(runtime) == 1

    recovered = runtime.deferred.get(call.id)
    assert recovered is not None
    assert recovered.status == "resolved"
    assert recovered.resolution == {"approved": True, "recovered": True}
    # The tool was not executed a second time.
    assert runtime.memory.list_files("alice", "notes") == []
    assert runtime.sessions.get(session.id).status == "idle"

    tool_results = [
        block
        for message in llm.requests[0]["messages"]
        if message["role"] == "user" and isinstance(message["content"], list)
        for block in message["content"]
        if isinstance(block, dict) and block.get("type") == "tool_result"
    ]
    assert len(tool_results) == 1


def test_instruction_change_can_be_denied(tmp_path):
    runtime, _llm, _sender = make_runtime(
        tmp_path,
        [
            tool_response(
                "memory_write",
                {"section": "instructions", "content": "以后回复都要简短。"},
            ),
            text_response("好的，不改。"),
        ],
    )

    runtime.post_event(user_id="alice", payload={"text": "以后回复我都要简短"})
    process_pending(runtime)
    session = runtime.sessions.latest(1)[0]

    runtime.post_event(
        user_id="alice",
        type="user_reply",
        session_id=session.id,
        payload={"approved": False, "text": "不要改"},
    )
    process_pending(runtime)

    assert "以后回复都要简短" not in runtime.memory.read("alice", "instructions")
    resumed = runtime.sessions.get(session.id)
    assert resumed is not None
    assert resumed.status == "idle"
