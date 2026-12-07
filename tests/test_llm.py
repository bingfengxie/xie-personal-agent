from __future__ import annotations

import anthropic
import pytest

from agent.loop import AnthropicLLM, DeepSeekLLM


def test_missing_anthropic_credentials_fail_fast(monkeypatch):
    class EmptyClient:
        api_key = None
        auth_token = None
        credentials = None
        _credentials = None

    monkeypatch.setattr(anthropic, "Anthropic", lambda: EmptyClient())
    with pytest.raises(RuntimeError, match="Anthropic 凭据"):
        AnthropicLLM()


def test_missing_deepseek_key_fails_fast(monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="DEEPSEEK_API_KEY"):
        DeepSeekLLM()


def test_deepseek_uses_anthropic_compatible_endpoint(monkeypatch):
    captured: dict[str, object] = {}

    class FakeClient:
        pass

    def fake_anthropic(**kwargs):
        captured.update(kwargs)
        return FakeClient()

    monkeypatch.setattr(anthropic, "Anthropic", fake_anthropic)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.delenv("DEEPSEEK_BASE_URL", raising=False)

    DeepSeekLLM()

    assert captured["api_key"] == "test-key"
    assert captured["base_url"] == "https://api.deepseek.com/anthropic"


def test_deepseek_call_uses_non_beta_messages(monkeypatch):
    captured: dict[str, object] = {}

    class FakeMessages:
        def create(self, **kwargs):
            captured.update(kwargs)
            return {"content": []}

    class FakeClient:
        def __init__(self):
            self.messages = FakeMessages()

    monkeypatch.setattr(anthropic, "Anthropic", lambda **kwargs: FakeClient())
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")

    llm = DeepSeekLLM()
    llm(model="deepseek-flash", max_tokens=10, messages=[])

    assert captured["model"] == "deepseek-flash"
    assert "betas" not in captured
    assert "fallbacks" not in captured
