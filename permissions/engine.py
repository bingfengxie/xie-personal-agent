"""Permission decisions for unattended tool calls.

For every tool call the agent must decide: run it, block it, or defer it until
the user answers. The policy below is the explicit rule table; a classifier can
tighten a decision (allow -> defer/block) but can never loosen one.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Protocol


class Decision(str, Enum):
    ALLOW = "allow"
    BLOCK = "block"
    DEFER = "defer"


@dataclass(frozen=True)
class PermissionResult:
    decision: Decision
    reason: str = ""


@dataclass(frozen=True)
class PermissionPolicy:
    allow: frozenset[str] = frozenset()
    block: frozenset[str] = frozenset()
    defer: frozenset[str] = frozenset({"ask_user"})
    default: Decision = Decision.BLOCK

    def evaluate(self, tool_name: str, tool_input: dict[str, Any]) -> PermissionResult:
        if tool_name in self.block:
            return PermissionResult(Decision.BLOCK, f"{tool_name} is blocked by policy")
        if tool_name in self.defer:
            return PermissionResult(Decision.DEFER, f"{tool_name} always waits for the user")
        if tool_name in self.allow:
            return PermissionResult(Decision.ALLOW)
        return PermissionResult(
            self.default, f"{tool_name} is not in the allow list"
        )


class RiskClassifier(Protocol):
    """Auto-mode style reviewer for higher-risk calls.

    Return None to leave the policy decision unchanged, or BLOCK/DEFER to
    tighten it. Allow results from a classifier are ignored.
    """

    def classify(
        self, tool_name: str, tool_input: dict[str, Any]
    ) -> PermissionResult | None: ...


class DefaultClassifier:
    """Small, understandable default. Add rules here or swap the whole class."""

    def classify(
        self, tool_name: str, tool_input: dict[str, Any]
    ) -> PermissionResult | None:
        if tool_name == "memory_write" and tool_input.get("section") == "instructions":
            return PermissionResult(
                Decision.DEFER,
                "changing standing user instructions requires approval",
            )
        return None


class PermissionEngine:
    def __init__(
        self,
        policy: PermissionPolicy | None = None,
        classifier: RiskClassifier | None = None,
    ):
        self.policy = policy or DEFAULT_POLICY
        self.classifier = classifier

    def evaluate(self, tool_name: str, tool_input: dict[str, Any]) -> PermissionResult:
        base = self.policy.evaluate(tool_name, tool_input)
        if base.decision is Decision.BLOCK:
            return base
        if self.classifier is not None:
            override = self.classifier.classify(tool_name, tool_input)
            if override is not None and override.decision in (
                Decision.BLOCK,
                Decision.DEFER,
            ):
                return override
        return base


DEFAULT_POLICY = PermissionPolicy(
    allow=frozenset(
        {
            "send_message",
            "set_timer",
            "list_timers",
            "memory_read",
            "memory_write",
        }
    ),
    block=frozenset(),
    defer=frozenset({"ask_user"}),
    default=Decision.BLOCK,
)
