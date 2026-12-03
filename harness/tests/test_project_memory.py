"""Tests for quote-verified `ProjectMemoryStore` (`EXT-04` / `facts.json`)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness.project_memory import ProjectMemoryStore


def test_quote_verified_fact_lifecycle_prune_and_secret_rejections(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    storage = tmp_path / "state"
    (ws / "config.py").write_text('TIMEOUT = 30\nAPI = "sk-12345678901234567890"\n', encoding="utf-8")
    (ws / ".env").write_text("SECRET=hello\n", encoding="utf-8")

    store = ProjectMemoryStore(ws, storage)
    fact = store.add_fact("Default timeout is 30s", rel_path="config.py", quote="TIMEOUT = 30")
    assert fact.rel_path == "config.py"
    assert store.facts_path.is_file()
    assert json.loads(store.facts_path.read_text(encoding="utf-8"))["version"] == 1

    # Snapshot wraps in <untrusted_content> and redacts secrets
    snap = store.snapshot()
    assert "<untrusted_content" in snap and "TIMEOUT = 30" in snap

    # Reject fabricated quote
    with pytest.raises(ValueError, match="цитата не найдена"):
        store.add_fact("Fake fact", rel_path="config.py", quote="TIMEOUT = 999")

    # Reject secret file & traversal
    with pytest.raises(ValueError, match="секретный"):
        store.add_fact("Env leak", rel_path=".env", quote="SECRET=hello")
    with pytest.raises(ValueError):
        store.add_fact("Escape", rel_path="../outside.txt", quote="x")

    # Modify file -> quote becomes stale -> pruned atomically
    (ws / "config.py").write_text("TIMEOUT = 60\n", encoding="utf-8")
    removed = store.prune_stale()
    assert removed == [fact.fact_id]
    assert store.list_facts() == []
