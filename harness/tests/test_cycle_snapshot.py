"""Cycle snapshot manifest, exclusions, volume limits, retention, and read_only isolation (SAF-01)."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from harness.port import ToolError
from harness.snapshot import create_snapshot, load_snapshot_manifest, prune_snapshots


def test_snapshot_excludes_and_marks_incomplete(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "node_modules" / "pkg").mkdir(parents=True)
    (ws / ".git").mkdir(parents=True)
    (ws / "src" / "app.py").write_text("print(1)\n", encoding="utf-8")
    (ws / ".env").write_text("KEY=1\n", encoding="utf-8")
    (ws / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (ws / "node_modules" / "pkg" / "index.js").write_text("x", encoding="utf-8")
    (ws / ".gitignore").write_text("ignored.log\n", encoding="utf-8")
    (ws / "ignored.log").write_text("log", encoding="utf-8")

    cycle_dir = ws / ".harness" / "cycles" / "c1"
    manifest = create_snapshot(ws, cycle_dir, "c1")
    paths = {f.path for f in manifest.files}
    assert paths == {".gitignore", "src/app.py"}
    assert manifest.complete is False
    reasons = {e.path: e.reason for e in manifest.excluded}
    assert reasons[".env"] == "secret_or_vcs"
    assert reasons[".git"] == "secret_or_vcs"
    assert reasons["node_modules"] == "cache_or_deps"
    assert reasons["ignored.log"] == "gitignore"
    assert ".harness/" in (ws / ".gitignore").read_text(encoding="utf-8")

    loaded = load_snapshot_manifest(cycle_dir)
    assert loaded.cycle_id == "c1"
    assert loaded.total_bytes == manifest.total_bytes


def test_snapshot_volume_and_file_limits_fail_closed(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_bytes(b"a" * 50)
    (ws / "b.txt").write_bytes(b"b" * 50)

    with pytest.raises(ToolError, match="лимит объёма"):
        create_snapshot(ws, tmp_path / "c_bytes", "c1", max_bytes=60)
    with pytest.raises(ToolError, match="лимит файлов"):
        create_snapshot(ws, tmp_path / "c_files", "c2", max_files=1)


def test_snapshot_read_only_does_not_touch_workspace(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("x = 1\n", encoding="utf-8")
    cycle_dir = tmp_path / "sessions" / "cycles" / "tok" / "c-ro"
    manifest = create_snapshot(ws, cycle_dir, "c-ro", read_only=True)
    assert len(manifest.files) == 1
    assert not (ws / ".gitignore").exists()
    assert not (ws / ".harness").exists()


def test_blob_retention_preserves_cycle_evidence_active_blobs_and_unrelated_files(tmp_path: Path) -> None:
    workspace = tmp_path / "work"
    workspace.mkdir()
    (workspace / "note.txt").write_text("baseline", encoding="utf-8")
    cycles = tmp_path / "cycles"
    old, active = cycles / "old", cycles / "active"
    expired = create_snapshot(workspace, old, "old")
    latest = create_snapshot(workspace, active, "active")
    for d, manifest in ((old, expired), (active, latest)):
        (d / "events.jsonl").write_text('{"event":"finished"}\n', encoding="utf-8")
        versions = d / "versions"
        versions.mkdir()
        (versions / ("a" * 64 + ".blob")).write_bytes(b"historical bytes")
        (versions / "user-notes.txt").write_text("keep", encoding="utf-8")
        assert (d / "blobs" / manifest.files[0].blob).is_file()
    removed = prune_snapshots(cycles, now=time.time() + 8 * 86400, active_cycle_id="active", preserve_evidence=True)
    assert removed == [old]
    assert not (old / "blobs" / expired.files[0].blob).exists()
    assert not (old / "versions" / ("a" * 64 + ".blob")).exists()
    assert (old / "versions" / "user-notes.txt").read_text(encoding="utf-8") == "keep"
    assert (old / "events.jsonl").is_file() and (old / "manifest.json").is_file()
    assert (active / "blobs" / latest.files[0].blob).is_file()
    assert (active / "versions" / ("a" * 64 + ".blob")).is_file()


def test_snapshot_retention_policy_keeps_5_or_7_days(tmp_path: Path) -> None:
    cycles_root = tmp_path / "cycles"
    now = 1_700_000_000.0
    for i in range(7):
        ws = tmp_path / f"ws_{i}"
        ws.mkdir()
        (ws / "f.txt").write_text(f"{i}", encoding="utf-8")
        cdir = cycles_root / f"c{i}"
        create_snapshot(ws, cdir, f"c{i}")
        stamp = now - (6 - i) * 3600  # c6 newest, c0 oldest within 1 day
        mf = cdir / "manifest.json"
        txt = mf.read_text(encoding="utf-8").replace('"created_at":', f'"_orig":')
        import json
        data = json.loads(mf.read_text(encoding="utf-8"))
        data["created_at"] = stamp
        mf.write_text(json.dumps(data), encoding="utf-8")

    # Make c4 older than 7 days to test age pruning too
    import json
    mf4 = cycles_root / "c4" / "manifest.json"
    d4 = json.loads(mf4.read_text(encoding="utf-8"))
    d4["created_at"] = now - 8 * 86400
    mf4.write_text(json.dumps(d4), encoding="utf-8")

    removed = prune_snapshots(cycles_root, now=now)
    remaining = sorted(p.name for p in cycles_root.iterdir())
    assert len(removed) >= 2
    assert "c4" not in remaining
    assert "c6" in remaining
