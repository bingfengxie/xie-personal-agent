from __future__ import annotations

import pytest

from permissions.credentials import CredentialProxy, CredentialRule, CredentialStore
from permissions.deferred import DeferredCallStore
from permissions.engine import (
    DEFAULT_POLICY,
    Decision,
    DefaultClassifier,
    PermissionEngine,
    PermissionPolicy,
    PermissionResult,
)
from storage import Database


def test_default_policy_allows_safe_tools_defers_ask_and_blocks_unknown():
    engine = PermissionEngine(DEFAULT_POLICY, DefaultClassifier())

    assert engine.evaluate("send_message", {}).decision is Decision.ALLOW
    assert engine.evaluate("memory_read", {}).decision is Decision.ALLOW
    assert engine.evaluate("ask_user", {}).decision is Decision.DEFER
    assert engine.evaluate("run_shell", {}).decision is Decision.BLOCK


def test_classifier_tightens_instruction_writes():
    engine = PermissionEngine(DEFAULT_POLICY, DefaultClassifier())
    result = engine.evaluate(
        "memory_write", {"section": "instructions", "content": "always be terse"}
    )
    assert result.decision is Decision.DEFER
    assert "instructions" in result.reason

    # Normal note writes stay allowed.
    assert (
        engine.evaluate("memory_write", {"section": "notes", "content": "x"}).decision
        is Decision.ALLOW
    )


def test_classifier_cannot_loosen_a_block():
    class AllowEverything:
        def classify(self, tool_name, tool_input):
            return PermissionResult(Decision.ALLOW)

    policy = PermissionPolicy(block=frozenset({"dangerous"}), default=Decision.BLOCK)
    engine = PermissionEngine(policy, AllowEverything())
    assert engine.evaluate("dangerous", {}).decision is Decision.BLOCK


def test_credentials_are_injected_only_for_configured_hosts():
    proxy = CredentialProxy(
        CredentialStore({"github": "s3cret"}),
        [CredentialRule("api.github.com", "github")],
    )

    headers = proxy.prepare("https://API.github.com/user", {"Accept": "json"})
    assert headers["Authorization"] == "Bearer s3cret"
    assert headers["Accept"] == "json"

    assert proxy.prepare("https://example.com/") == {}
    assert proxy.has_rule("https://api.github.com/repos") is True


def test_missing_credential_raises():
    proxy = CredentialProxy(
        CredentialStore(), [CredentialRule("api.example.com", "missing")]
    )
    with pytest.raises(KeyError):
        proxy.prepare("https://api.example.com/x")


def test_credential_store_from_env():
    store = CredentialStore.from_env({"AGENT_CREDENTIALS": '{"token": "abc"}'})
    assert store.get("token") == "abc"


def test_deferred_call_lifecycle(tmp_path):
    store = DeferredCallStore(Database(tmp_path / "agent.db"))
    call = store.create(
        user_id="alice",
        session_id="ses_1",
        tool_use_id="toolu_1",
        tool_name="ask_user",
        tool_input={"question": "which one?"},
        reason="needs input",
    )

    assert [item.id for item in store.pending_for_session("ses_1")] == [call.id]
    store.resolve(call.id, {"approved": True, "text": "the first one"})

    assert store.pending_for_session("ses_1") == []
    resolved = store.get(call.id)
    assert resolved is not None
    assert resolved.status == "resolved"
    assert resolved.resolution == {"approved": True, "text": "the first one"}
    assert store.counts() == {"resolved": 1}
