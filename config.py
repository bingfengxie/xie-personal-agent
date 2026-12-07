"""Runtime configuration, loaded from the environment (and optional .env)."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path


def load_dotenv(path: str | Path = ".env") -> None:
    """Tiny .env reader so the project needs no extra dependency."""
    p = Path(path)
    if not p.exists():
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("\"'")
        if key and key not in os.environ:
            os.environ[key] = value


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return int(raw) if raw else default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    return float(raw) if raw else default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    data_dir: Path = Path("data")
    host: str = "127.0.0.1"
    port: int = 8765
    provider: str = "deepseek"
    model: str = "deepseek-flash"
    agent_name: str = "Personal Agent"
    max_tokens: int = 16000
    max_iterations: int = 24
    effort: str = "high"
    prompt_cache: bool = True
    worker_poll_seconds: float = 1.0
    scheduler_interval_seconds: float = 1.0
    dispatcher_interval_seconds: float = 0.5
    batch_size: int = 10
    max_event_attempts: int = 3
    max_send_attempts: int = 3
    outbox_pace_seconds: float = 0.0
    dedupe_window_seconds: float = 60.0

    @property
    def db_path(self) -> Path:
        return self.data_dir / "agent.db"

    @property
    def memory_dir(self) -> Path:
        return self.data_dir / "memory"

    @property
    def outbox_log_path(self) -> Path:
        return self.data_dir / "outbox.jsonl"

    @classmethod
    def from_env(cls) -> "Settings":
        provider = os.environ.get("AGENT_PROVIDER", "deepseek").strip().lower()
        default_model = (
            "claude-opus-5-5" if provider == "anthropic" else "deepseek-flash"
        )
        return cls(
            data_dir=Path(os.environ.get("AGENT_DATA_DIR", "data")),
            host=os.environ.get("AGENT_HOST", "127.0.0.1"),
            port=_env_int("AGENT_PORT", 8765),
            provider=provider,
            model=os.environ.get("AGENT_MODEL", default_model),
            agent_name=os.environ.get("AGENT_NAME", "Personal Agent"),
            max_tokens=_env_int("AGENT_MAX_TOKENS", 16000),
            max_iterations=_env_int("AGENT_MAX_ITERATIONS", 24),
            effort=os.environ.get("AGENT_EFFORT", "high"),
            prompt_cache=_env_bool("AGENT_PROMPT_CACHE", True),
            worker_poll_seconds=_env_float("AGENT_WORKER_POLL", 1.0),
            scheduler_interval_seconds=_env_float("AGENT_SCHEDULER_INTERVAL", 1.0),
            dispatcher_interval_seconds=_env_float("AGENT_DISPATCHER_INTERVAL", 0.5),
            batch_size=_env_int("AGENT_BATCH_SIZE", 10),
            max_event_attempts=_env_int("AGENT_MAX_EVENT_ATTEMPTS", 3),
            max_send_attempts=_env_int("AGENT_MAX_SEND_ATTEMPTS", 3),
            outbox_pace_seconds=_env_float("AGENT_OUTBOX_PACE", 0.0),
            dedupe_window_seconds=_env_float("AGENT_DEDUPE_WINDOW", 60.0),
        )

    def with_overrides(self, **kwargs: object) -> "Settings":
        clean = {key: value for key, value in kwargs.items() if value is not None}
        return replace(self, **clean)
