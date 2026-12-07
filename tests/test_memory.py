from __future__ import annotations

import pytest

from memory.store import MemoryStore


def test_write_read_and_index(tmp_path):
    memory = MemoryStore(tmp_path)
    memory.write("alice", "notes", "喜欢简洁的回复", "preferences")
    memory.write("alice", "progress", "已完成第一章", "book.md")

    assert memory.read("alice", "notes", "preferences.md") == "喜欢简洁的回复"
    assert memory.list_files("alice", "notes") == ["preferences.md"]
    assert memory.list_files("alice", "progress") == ["book.md"]


def test_instructions_are_written_and_loaded(tmp_path):
    memory = MemoryStore(tmp_path)
    memory.write("alice", "instructions", "永远用中文回答，先说结论。")

    baseline = memory.load_baseline("alice")
    assert "永远用中文回答，先说结论。" in baseline


def test_path_traversal_is_rejected(tmp_path):
    memory = MemoryStore(tmp_path)
    with pytest.raises(ValueError):
        memory.write("alice", "notes", "x", "../escape")
    with pytest.raises(ValueError):
        memory.write("alice", "notes", "x", "sub/dir")
    with pytest.raises(ValueError):
        memory.read("alice", "notes", "..")


def test_baseline_lists_files_and_recent_messages(tmp_path):
    memory = MemoryStore(tmp_path)
    memory.write("alice", "notes", "note body", "profile")
    memory.write("alice", "progress", "progress body", "task-a")
    memory.record_outgoing("alice", "提醒你下午开会")

    baseline = memory.load_baseline("alice")
    assert "profile.md" in baseline
    assert "task-a.md" in baseline
    assert "提醒你下午开会" in baseline
    # Only the index is loaded, not the note bodies.
    assert "note body" not in baseline
    assert "progress body" not in baseline


def test_invalid_user_and_oversized_files(tmp_path):
    memory = MemoryStore(tmp_path)
    with pytest.raises(ValueError):
        memory.user_root("../alice")
    with pytest.raises(ValueError):
        memory.write("alice", "notes", "x" * 200_001, "big")
