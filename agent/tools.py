"""Tool definitions and execution for the agent loop.

The tool surface is intentionally small: communicate, schedule, remember, and
ask. Add a tool here and give it a policy entry in `permissions/engine.py`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from memory.store import MemoryStore
from outbox.store import OutboxStore
from storage import to_iso, utcnow
from timers.store import TIMER_KINDS, TimerStore

MEMORY_SECTIONS = ("instructions", "notes", "progress")

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "send_message",
        "description": (
            "把一条消息放进发件箱，送达用户。一次运行通常只调用一次，"
            "把需要说的内容合并成一条。没有值得说的内容就不要调用。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要发送给用户的消息正文"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "set_timer",
        "description": (
            "安排未来唤醒自己。followup 是一次性跟进（需要 delay_seconds）；"
            "schedule 是固定周期任务（需要 recurrence_seconds）。到点后会以 timer "
            "事件进入 inbox，并带上 wake_message。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": list(TIMER_KINDS)},
                "delay_seconds": {
                    "type": "number",
                    "description": "followup 必填：多少秒后触发；schedule 可选：首次延迟",
                },
                "recurrence_seconds": {
                    "type": "number",
                    "description": "schedule 必填：触发周期（秒）",
                },
                "wake_message": {
                    "type": "string",
                    "description": "触发时希望自己看到并执行的提示",
                },
                "reason": {"type": "string", "description": "为什么安排这个定时器"},
            },
            "required": ["kind", "wake_message"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_timers",
        "description": "列出当前用户所有活跃的定时器。",
        "input_schema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "memory_read",
        "description": (
            "读取持久记忆。section=instructions 返回长期指令；"
            "section=notes/progress 时用 name 指定文件名。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "section": {"type": "string", "enum": list(MEMORY_SECTIONS)},
                "name": {
                    "type": "string",
                    "description": "notes/progress 下的文件名，例如 project-x.md",
                },
            },
            "required": ["section"],
            "additionalProperties": False,
        },
    },
    {
        "name": "memory_write",
        "description": (
            "写入持久记忆。notes 保存关于用户的事实和偏好；progress 保存任务进度；"
            "instructions 保存用户要求长期遵守的规则（需要用户批准）。"
            "只保存以后无法再查到的信息。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "section": {"type": "string", "enum": list(MEMORY_SECTIONS)},
                "name": {
                    "type": "string",
                    "description": "notes/progress 下的文件名；instructions 忽略此字段",
                },
                "content": {"type": "string", "description": "完整文件内容"},
            },
            "required": ["section", "content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "ask_user",
        "description": (
            "向用户提问或请求批准。调用后本次运行暂停；用户回复会作为事件唤醒你，"
            "并在同一个 session 中继续。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "要问用户的问题"},
                "options": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选项（可选）",
                },
            },
            "required": ["question"],
            "additionalProperties": False,
        },
    },
]


class ToolError(Exception):
    """A tool-level failure returned to the model as an error tool_result."""


@dataclass(frozen=True)
class ToolContext:
    user_id: str
    session_id: str


class ToolExecutor:
    def __init__(
        self,
        memory: MemoryStore,
        outbox: OutboxStore,
        timers: TimerStore,
    ):
        self.memory = memory
        self.outbox = outbox
        self.timers = timers
        self._handlers = {
            "send_message": self._send_message,
            "set_timer": self._set_timer,
            "list_timers": self._list_timers,
            "memory_read": self._memory_read,
            "memory_write": self._memory_write,
            "ask_user": self._ask_user,
        }

    def execute(
        self, name: str, tool_input: dict[str, Any], context: ToolContext
    ) -> str:
        if not isinstance(tool_input, dict):
            raise ToolError("tool input must be a JSON object")
        handler = self._handlers.get(name)
        if handler is None:
            raise ToolError(f"unknown tool: {name}")
        return handler(tool_input, context)

    # ---------------------------------------------------------------- tools
    def _send_message(self, data: dict[str, Any], context: ToolContext) -> str:
        text = _string(data, "text").strip()
        if not text:
            raise ToolError("message text is empty")
        message = self.outbox.enqueue(
            user_id=context.user_id,
            text=text,
            session_id=context.session_id,
            kind="message",
        )
        self.memory.record_outgoing(context.user_id, text)
        return f"Message queued to outbox ({message.id})."

    def _set_timer(self, data: dict[str, Any], context: ToolContext) -> str:
        kind = _choice(data, "kind", TIMER_KINDS)
        wake_message = _string(data, "wake_message").strip()
        if not wake_message:
            raise ToolError("wake_message is required")
        reason = _optional_string(data, "reason")

        if kind == "followup":
            delay = _number(data, "delay_seconds")
            if delay < 0:
                raise ToolError("delay_seconds must be >= 0")
            recurrence: int | None = None
            session_id: str | None = context.session_id
        else:
            recurrence = int(round(_number(data, "recurrence_seconds")))
            if recurrence < 1:
                raise ToolError("recurrence_seconds must be at least 1 second")
            delay = _optional_number(data, "delay_seconds", float(recurrence))
            if delay < 0:
                raise ToolError("delay_seconds must be >= 0")
            # Recurring work starts a fresh session each time.
            session_id = None

        fire_at = utcnow() + timedelta(seconds=int(round(delay)))
        timer = self.timers.add(
            user_id=context.user_id,
            kind=kind,
            fire_at=fire_at,
            recurrence_seconds=recurrence,
            payload={"wake_message": wake_message, "reason": reason},
            session_id=session_id,
        )
        return f"{kind} timer {timer.id} scheduled for {to_iso(fire_at)}."

    def _list_timers(self, data: dict[str, Any], context: ToolContext) -> str:
        timers = self.timers.list_active(context.user_id)
        if not timers:
            return "No active timers."
        lines = []
        for timer in timers:
            wake = str(timer.payload.get("wake_message", ""))[:200]
            lines.append(
                f"- {timer.id} | {timer.kind} | next={timer.fire_at} | {wake}"
            )
        return "\n".join(lines)

    def _memory_read(self, data: dict[str, Any], context: ToolContext) -> str:
        section = _choice(data, "section", MEMORY_SECTIONS)
        name = _optional_string(data, "name") or None
        try:
            return self.memory.read(context.user_id, section, name)
        except (FileNotFoundError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    def _memory_write(self, data: dict[str, Any], context: ToolContext) -> str:
        section = _choice(data, "section", MEMORY_SECTIONS)
        content = data.get("content")
        if not isinstance(content, str):
            raise ToolError("content must be a string")
        name = _optional_string(data, "name") or None
        try:
            filename = self.memory.write(context.user_id, section, content, name)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        return f"Wrote {section}/{filename}."

    def _ask_user(self, data: dict[str, Any], context: ToolContext) -> str:
        raise ToolError("ask_user is a deferred tool and must not execute directly")


# ------------------------------------------------------------------ helpers
def _string(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise ToolError(f"{key} must be a string")
    return value


def _optional_string(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ToolError(f"{key} must be a string")
    return value


def _number(data: dict[str, Any], key: str) -> float:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolError(f"{key} must be a number")
    value = float(value)
    if not math.isfinite(value):
        raise ToolError(f"{key} must be finite")
    return value


def _optional_number(data: dict[str, Any], key: str, default: float) -> float:
    if data.get(key) is None:
        return default
    return _number(data, key)


def _choice(data: dict[str, Any], key: str, choices: tuple[str, ...]) -> str:
    value = data.get(key)
    if value not in choices:
        raise ToolError(f"{key} must be one of {choices}")
    return str(value)
