"""File-based durable memory.

Memory lives outside the worker, one directory per user:

    <root>/<user_id>/
        instructions.md      # standing instructions, loaded every run
        notes/               # what the agent learned about the user
        progress/            # per-task progress files
        messages.jsonl       # what the agent already told the user

Only instructions and small indexes are loaded into every run. Notes and
progress files are read on demand, which keeps the per-run context lean.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from storage import to_iso, utcnow, validate_user_id

MAX_FILE_CHARS = 200_000
MAX_BASELINE_MESSAGE_CHARS = 1_000

INSTRUCTIONS_TEMPLATE = """# 用户长期指令

（在这里写下希望助理长期遵守的规则；每次运行都会加载本文件。）
"""


class MemoryStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------------- paths
    def user_root(self, user_id: str) -> Path:
        user_id = validate_user_id(user_id)
        path = self.root / user_id
        (path / "notes").mkdir(parents=True, exist_ok=True)
        (path / "progress").mkdir(parents=True, exist_ok=True)
        instructions = path / "instructions.md"
        if not instructions.exists():
            instructions.write_text(INSTRUCTIONS_TEMPLATE, encoding="utf-8")
        return path

    def _section_dir(self, user_id: str, section: str) -> Path:
        root = self.user_root(user_id)
        if section == "notes":
            return root / "notes"
        if section == "progress":
            return root / "progress"
        raise ValueError(f"unknown memory section: {section}")

    @staticmethod
    def _normalize_name(name: str) -> str:
        if not isinstance(name, str):
            raise ValueError("memory file name must be a string")
        name = name.strip()
        base = name[:-3] if name.endswith(".md") else name
        if not base or len(base) > 100:
            raise ValueError("memory file name must be 1-100 characters")
        if base.startswith(".") or "/" in base or "\\" in base or "\x00" in base:
            raise ValueError("memory file name may not contain path separators")
        if base in {".", ".."}:
            raise ValueError("invalid memory file name")
        return f"{base}.md"

    @staticmethod
    def _atomic_write(path: Path, content: str) -> None:
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".memory-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    # --------------------------------------------------------------- public
    def list_files(self, user_id: str, section: str) -> list[str]:
        return sorted(
            path.name
            for path in self._section_dir(user_id, section).glob("*.md")
            if not path.name.startswith(".")
        )

    def read(self, user_id: str, section: str, name: str | None = None) -> str:
        root = self.user_root(user_id)
        if section == "instructions":
            return (root / "instructions.md").read_text(encoding="utf-8")

        if not name:
            raise ValueError(f"section '{section}' requires a file name")
        filename = self._normalize_name(name)
        path = self._section_dir(user_id, section) / filename
        if not path.exists():
            available = ", ".join(self.list_files(user_id, section)) or "(empty)"
            raise FileNotFoundError(f"{section}/{filename} not found; available: {available}")
        return path.read_text(encoding="utf-8")

    def write(
        self,
        user_id: str,
        section: str,
        content: str,
        name: str | None = None,
    ) -> str:
        if not isinstance(content, str):
            raise ValueError("content must be a string")
        if len(content) > MAX_FILE_CHARS:
            raise ValueError(f"content is too large (max {MAX_FILE_CHARS} characters)")

        if section == "instructions":
            path = self.user_root(user_id) / "instructions.md"
            self._atomic_write(path, content)
            return "instructions.md"

        if not name:
            raise ValueError(f"section '{section}' requires a file name")
        filename = self._normalize_name(name)
        path = self._section_dir(user_id, section) / filename
        self._atomic_write(path, content)
        return filename

    def record_outgoing(self, user_id: str, text: str) -> None:
        text = text.strip()
        if not text:
            return
        path = self.user_root(user_id) / "messages.jsonl"
        entry = {"at": to_iso(utcnow()), "text": text}
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def recent_messages(self, user_id: str, limit: int = 8) -> list[dict[str, Any]]:
        path = self.user_root(user_id) / "messages.jsonl"
        if not path.exists():
            return []
        entries: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(entry, dict):
                entries.append(entry)
        return entries[-max(1, limit):]

    # -------------------------------------------------------------- baseline
    def load_baseline(self, user_id: str, max_messages: int = 8) -> str:
        """Lean context loaded at the start of every run."""
        root = self.user_root(user_id)
        instructions = (root / "instructions.md").read_text(encoding="utf-8").strip()

        def render_index(section: str) -> str:
            files = self.list_files(user_id, section)
            if not files:
                return "- (empty)"
            return "\n".join(f"- {name}" for name in files)

        recent = self.recent_messages(user_id, max_messages)
        if recent:
            recent_lines = []
            for entry in recent:
                text = str(entry.get("text", ""))
                if len(text) > MAX_BASELINE_MESSAGE_CHARS:
                    text = text[:MAX_BASELINE_MESSAGE_CHARS] + " …(truncated)"
                recent_lines.append(f"- [{entry.get('at', '')}] {text}")
            recent_block = "\n".join(recent_lines)
        else:
            recent_block = "- (none)"

        return (
            "# Durable memory\n\n"
            "## User instructions\n"
            f"{instructions or '(none)'}\n\n"
            "## Notes index\n"
            "Use memory_read(section=\"notes\", name=...) to open a file.\n"
            f"{render_index('notes')}\n\n"
            "## Task progress index\n"
            "Use memory_read(section=\"progress\", name=...) to open a file.\n"
            f"{render_index('progress')}\n\n"
            "## Recently told the user (do not repeat)\n"
            f"{recent_block}\n"
        )
