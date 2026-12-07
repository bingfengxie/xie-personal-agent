"""Credential store and proxy.

The recommended production pattern is a proxy outside the agent's environment:
the agent sends requests without credentials, and the proxy injects them at
egress. This module implements the same contract in-process so the rest of the
agent never holds a credential in its prompt or tool input.

Use it from any future HTTP tool:

    headers = proxy.prepare(url, headers)
    requests.get(url, headers=headers)

For a real deployment, run `CredentialProxy` as a separate service and point
the tool's base URL at it instead.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Mapping
from urllib.parse import urlparse


@dataclass(frozen=True)
class CredentialRule:
    host: str
    secret_name: str
    header: str = "Authorization"
    scheme: str = "Bearer"


class CredentialStore:
    def __init__(self, secrets: Mapping[str, str] | None = None):
        self._secrets = dict(secrets or {})

    def get(self, name: str) -> str:
        try:
            return self._secrets[name]
        except KeyError as exc:
            raise KeyError(f"credential '{name}' is not configured") from exc

    def has(self, name: str) -> bool:
        return name in self._secrets

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "CredentialStore":
        """Read AGENT_CREDENTIALS as a JSON object of {secret_name: value}."""
        env = os.environ if env is None else env
        raw = env.get("AGENT_CREDENTIALS", "").strip()
        if not raw:
            return cls()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError("AGENT_CREDENTIALS must be valid JSON") from exc
        if not isinstance(data, dict):
            raise ValueError("AGENT_CREDENTIALS must be a JSON object")
        return cls({str(key): str(value) for key, value in data.items()})


class CredentialProxy:
    def __init__(
        self,
        store: CredentialStore,
        rules: list[CredentialRule] | tuple[CredentialRule, ...] = (),
    ):
        self.store = store
        self.rules = list(rules)

    def prepare(
        self, url: str, headers: Mapping[str, str] | None = None
    ) -> dict[str, str]:
        """Return headers with the matching host's credential injected."""
        prepared = dict(headers or {})
        host = (urlparse(url).hostname or "").lower()
        for rule in self.rules:
            if host != rule.host.lower():
                continue
            secret = self.store.get(rule.secret_name)
            value = f"{rule.scheme} {secret}".strip()
            prepared[rule.header] = value
            break
        return prepared

    def has_rule(self, url: str) -> bool:
        host = (urlparse(url).hostname or "").lower()
        return any(rule.host.lower() == host for rule in self.rules)
