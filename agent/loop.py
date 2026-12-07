"""The agent loop that runs inside one session.

A run loads the system prompt, tool definitions and a lean memory baseline,
calls the configured model, executes tool calls within the permission policy,
and writes the transcript back to the session store. A deferred call ends the
run mid-call; the next run resumes it with the user's answer.

The default transport is DeepSeek's Anthropic-compatible Messages endpoint.
Claude remains available by setting AGENT_PROVIDER=anthropic.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from typing import Any, Callable

from agent.prompts import build_system_prompt
from agent.sessions import Session, SessionStore
from agent.tools import TOOL_DEFINITIONS, ToolContext, ToolExecutor
from memory.store import MemoryStore
from outbox.store import OutboxStore
from permissions.deferred import DeferredCall, DeferredCallStore, DeferredResolution
from permissions.engine import Decision, PermissionEngine

logger = logging.getLogger(__name__)


class AgentError(RuntimeError):
    pass


class AgentRefusal(AgentError):
    pass


@dataclass
class RunOutcome:
    session_id: str
    status: str
    messages_sent: int
    deferred_id: str | None = None


class DeepSeekLLM:
    """DeepSeek via its Anthropic-compatible Messages endpoint.

    Docs: https://api-docs.deepseek.com/guides/anthropic_api/
    DeepSeek accepts the same tools / tool_use / tool_result shapes as the
    agent loop already uses, so only the transport changes.
    """

    def __init__(self) -> None:
        try:
            import anthropic
        except ImportError as exc:  # pragma: no cover - depends on the environment
            raise RuntimeError(
                "The anthropic package is required. Run `uv sync` first."
            ) from exc

        api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError(
                "没有找到 DEEPSEEK_API_KEY。请在启动 serve 的终端设置 "
                "DEEPSEEK_API_KEY（或写入 .env），然后重启。"
            )

        base_url = os.environ.get(
            "DEEPSEEK_BASE_URL", "https://api.deepseek.com/anthropic"
        ).strip()
        self._client = anthropic.Anthropic(api_key=api_key, base_url=base_url)

    def __call__(self, **params: Any) -> Any:
        # DeepSeek ignores anthropic-beta; use the non-beta Messages API and
        # do not send Anthropic-only fields such as fallbacks.
        return self._client.messages.create(**params)


class AnthropicLLM:
    """Claude transport, injectable so tests can use a fake."""

    def __init__(self) -> None:
        try:
            import anthropic
        except ImportError as exc:  # pragma: no cover - depends on the environment
            raise RuntimeError(
                "The anthropic package is required. Run `uv sync` first."
            ) from exc

        client = anthropic.Anthropic()
        if not any(
            getattr(client, attr, None)
            for attr in ("api_key", "auth_token", "credentials", "_credentials")
        ):
            raise RuntimeError(
                "没有找到 Anthropic 凭据。请先运行 `ant auth login`，"
                "或在启动 serve 的终端设置 ANTHROPIC_API_KEY / "
                "ANTHROPIC_AUTH_TOKEN，然后重启。"
            )
        self._client = client

    def __call__(self, **params: Any) -> Any:
        return self._client.beta.messages.create(
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            **params,
        )


class AgentLoop:
    def __init__(
        self,
        *,
        sessions: SessionStore,
        memory: MemoryStore,
        outbox: OutboxStore,
        deferred: DeferredCallStore,
        permissions: PermissionEngine,
        tool_executor: ToolExecutor,
        llm: Callable[..., Any],
        agent_name: str = "Personal Agent",
        model: str = "claude-opus-5-5",
        max_tokens: int = 16000,
        max_iterations: int = 24,
        effort: str = "high",
        prompt_cache: bool = True,
    ):
        self.sessions = sessions
        self.memory = memory
        self.outbox = outbox
        self.deferred = deferred
        self.permissions = permissions
        self.tool_executor = tool_executor
        self.llm = llm
        self.model = model
        self.max_tokens = max_tokens
        self.max_iterations = max(1, max_iterations)
        self.effort = effort
        self.prompt_cache = prompt_cache
        self.system_prompt = build_system_prompt(agent_name)

    # ------------------------------------------------------------------ run
    def run(
        self,
        session: Session,
        *,
        trigger_text: str | None = None,
        resolution: DeferredResolution | None = None,
        extra_text: str | None = None,
    ) -> RunOutcome:
        messages = list(session.messages)

        if resolution is not None:
            call = resolution.call
            existing_result = _find_tool_result(messages, call.tool_use_id)
            if existing_result is not None:
                # A previous attempt saved the tool_result but died before
                # marking the deferred call resolved. Never execute twice.
                logger.warning(
                    "recovering deferred call %s with an existing tool_result", call.id
                )
                self.deferred.resolve(call.id, {"approved": True, "recovered": True})
                if extra_text:
                    messages.append({"role": "user", "content": extra_text})
            else:
                result_text, is_error, record = self._resolve_deferred(
                    resolution, session
                )
                blocks: list[dict[str, Any]] = [
                    {
                        "type": "tool_result",
                        "tool_use_id": call.tool_use_id,
                        "content": result_text,
                    }
                ]
                if is_error:
                    blocks[0]["is_error"] = True
                if extra_text:
                    blocks.append({"type": "text", "text": extra_text})
                messages.append({"role": "user", "content": blocks})
                # Save the valid tool_use/tool_result pair before resolving the
                # call, so a crash leaves a recoverable transcript.
                self.sessions.save_messages(session.id, messages, status="active")
                self.deferred.resolve(call.id, record)
        else:
            if not trigger_text:
                raise AgentError("a run needs either a trigger text or a resolution")
            messages.append({"role": "user", "content": trigger_text})

        baseline = self.memory.load_baseline(session.user_id)
        sent = 0

        for _ in range(self.max_iterations):
            response = self._request(messages, baseline)
            stop_reason = _get(response, "stop_reason")

            if stop_reason == "refusal":
                details = _get(response, "stop_details") or {}
                category = _get(details, "category")
                explanation = _get(details, "explanation", "")
                raise AgentRefusal(f"model refusal ({category}): {explanation}")

            content = [
                _block_to_dict(block) for block in (_get(response, "content") or [])
            ]
            messages.append({"role": "assistant", "content": content})

            if stop_reason == "pause_turn":
                continue

            tool_uses = [block for block in content if block.get("type") == "tool_use"]
            if not tool_uses:
                if stop_reason == "max_tokens":
                    logger.warning("response hit max_tokens: session=%s", session.id)
                final_text = "\n".join(
                    str(block.get("text", ""))
                    for block in content
                    if block.get("type") == "text"
                )
                logger.info(
                    "run ended: session=%s sends=%s final_text=%r",
                    session.id,
                    sent,
                    final_text[:300],
                )
                break

            # DeepSeek ignores disable_parallel_tool_use, so handle any number
            # of tool calls in one assistant turn.
            calls: list[tuple[dict[str, Any], str, dict[str, Any], Any]] = []
            for tool_use in tool_uses:
                tool_name = str(tool_use.get("name", ""))
                raw_input = tool_use.get("input")
                tool_input = raw_input if isinstance(raw_input, dict) else {}
                decision = self.permissions.evaluate(tool_name, tool_input)
                logger.debug(
                    "tool=%s decision=%s reason=%s",
                    tool_name,
                    decision.decision.value,
                    decision.reason,
                )
                calls.append((tool_use, tool_name, tool_input, decision))

            deferred_calls = [
                item for item in calls if item[3].decision is Decision.DEFER
            ]

            # A single deferred call pauses the run cleanly.
            if len(calls) == 1 and deferred_calls:
                tool_use, _name, _input, decision = calls[0]
                call = self._defer(session, tool_use, decision.reason)
                self.sessions.save_messages(session.id, messages, status="waiting")
                return RunOutcome(
                    session_id=session.id,
                    status="waiting",
                    messages_sent=sent,
                    deferred_id=call.id,
                )

            tool_results: list[dict[str, Any]] = []
            for tool_use, tool_name, tool_input, decision in calls:
                tool_use_id = tool_use.get("id", "")

                if decision.decision is Decision.DEFER:
                    # A parallel batch cannot pause halfway: every tool_use in
                    # the assistant message needs a tool_result. Ask the model
                    # to retry the deferred tool on its own.
                    tool_results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": tool_use_id,
                            "content": (
                                "This tool needs user input and must be called "
                                "alone. Retry it without other tools in the next "
                                "turn."
                            ),
                            "is_error": True,
                        }
                    )
                    continue

                if decision.decision is Decision.BLOCK:
                    tool_results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": tool_use_id,
                            "content": f"Blocked by policy: {decision.reason}",
                            "is_error": True,
                        }
                    )
                    continue

                result_text, is_error = self._execute_tool(
                    tool_name, tool_input, session
                )
                if not is_error and tool_name == "send_message":
                    sent += 1
                tool_result = {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": result_text,
                }
                if is_error:
                    tool_result["is_error"] = True
                tool_results.append(tool_result)

            messages.append({"role": "user", "content": tool_results})
        else:
            logger.warning("run hit max_iterations=%s: session=%s", self.max_iterations, session.id)

        self.sessions.save_messages(session.id, messages, status="idle")
        return RunOutcome(session_id=session.id, status="idle", messages_sent=sent)

    # ------------------------------------------------------------- internals
    def _request(self, messages: list[dict[str, Any]], baseline: str) -> Any:
        if self.prompt_cache:
            system = [
                {
                    "type": "text",
                    "text": self.system_prompt,
                    "cache_control": {"type": "ephemeral"},
                },
                {"type": "text", "text": baseline},
            ]
        else:
            system = [{"type": "text", "text": self.system_prompt + "\n\n" + baseline}]

        response = self.llm(
            model=self.model,
            max_tokens=self.max_tokens,
            system=system,
            tools=TOOL_DEFINITIONS,
            messages=messages,
            thinking={"type": "adaptive"},
            output_config={"effort": self.effort},
            tool_choice={"type": "auto", "disable_parallel_tool_use": True},
        )

        usage = _get(response, "usage")
        if usage is not None:
            logger.debug(
                "usage: input=%s output=%s cache_read=%s cache_write=%s",
                _get(usage, "input_tokens"),
                _get(usage, "output_tokens"),
                _get(usage, "cache_read_input_tokens"),
                _get(usage, "cache_creation_input_tokens"),
            )
        return response

    def _execute_tool(
        self, name: str, tool_input: dict[str, Any], session: Session
    ) -> tuple[str, bool]:
        try:
            result = self.tool_executor.execute(
                name,
                tool_input,
                ToolContext(user_id=session.user_id, session_id=session.id),
            )
            return result, False
        except Exception as exc:
            logger.warning("tool %s failed: %s", name, exc)
            return f"Tool error: {exc}", True

    def _resolve_deferred(
        self, resolution: DeferredResolution, session: Session
    ) -> tuple[str, bool, dict[str, Any]]:
        """Execute an approved/answered deferred call without marking it done."""
        call = resolution.call

        if call.tool_name == "ask_user":
            answer = resolution.text.strip() or "(the user gave no answer)"
            return answer, False, {"approved": True, "text": answer}

        if not resolution.approved:
            note = resolution.text.strip() or "The user denied this action."
            return note, True, {"approved": False, "text": note}

        try:
            result = self.tool_executor.execute(
                call.tool_name,
                call.tool_input,
                ToolContext(user_id=session.user_id, session_id=session.id),
            )
        except Exception as exc:
            return f"Tool error: {exc}", True, {"approved": True, "error": str(exc)}

        return result, False, {"approved": True, "text": resolution.text}

    def _defer(
        self, session: Session, tool_use: dict[str, Any], reason: str
    ) -> DeferredCall:
        tool_name = str(tool_use.get("name", ""))
        tool_input = tool_use.get("input") or {}
        call = self.deferred.create(
            user_id=session.user_id,
            session_id=session.id,
            tool_use_id=str(tool_use.get("id", "")),
            tool_name=tool_name,
            tool_input=tool_input,
            reason=reason,
        )

        if tool_name == "ask_user":
            question = str(tool_input.get("question") or "The agent needs your input.")
            text = question
            options = tool_input.get("options")
            if isinstance(options, list) and options:
                text += "\n" + "\n".join(f"- {option}" for option in options)
            payload = {
                "deferred_id": call.id,
                "session_id": session.id,
                "tool_name": tool_name,
                "question": question,
                "options": options if isinstance(options, list) else [],
            }
        else:
            rendered = json.dumps(tool_input, ensure_ascii=False)
            if len(rendered) > 1200:
                rendered = rendered[:1200] + " …(truncated)"
            text = (
                f"需要你批准执行 `{tool_name}`。\n"
                f"原因：{reason or '该操作需要用户确认'}\n"
                f"参数：{rendered}"
            )
            payload = {
                "deferred_id": call.id,
                "session_id": session.id,
                "tool_name": tool_name,
                "reason": reason,
            }

        self.outbox.enqueue(
            user_id=session.user_id,
            text=text,
            session_id=session.id,
            kind="approval_request",
            payload=payload,
        )
        self.memory.record_outgoing(session.user_id, f"[请求用户] {text}")
        return call


# ------------------------------------------------------------------ helpers
def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _find_tool_result(
    messages: list[dict[str, Any]], tool_use_id: str
) -> str | None:
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_result"
                and block.get("tool_use_id") == tool_use_id
            ):
                return str(block.get("content", ""))
    return None


def _block_to_dict(block: Any) -> dict[str, Any]:
    if isinstance(block, dict):
        return dict(block)
    if hasattr(block, "model_dump"):
        return block.model_dump(exclude_none=True)
    if hasattr(block, "to_dict"):
        return block.to_dict()
    raise AgentError(f"cannot serialize content block: {type(block)!r}")
