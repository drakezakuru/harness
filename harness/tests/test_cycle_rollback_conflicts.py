"""Conflict-safe 3-way rollback tests (SAF-03)."""

from __future__ import annotations

from pathlib import Path

from sqwidix.atomic_write import atomic_write_text
from sqwidix.rollback import apply_rollback, preview_rollback
from sqwidix.snapshot import create_snapshot


def test_cycle_rollback_conflicts_and_created_deleted(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "clean.txt").write_text("base-clean", encoding="utf-8")
    (ws / "conflict.txt").write_text("base-conflict", encoding="utf-8")
    (ws / "unchanged.txt").write_text("base-unchanged", encoding="utf-8")

    cdir = tmp_path / "cycle"
    manifest = create_snapshot(ws, cdir, "c1")

    r_clean = atomic_write_text(ws / "clean.txt", "agent-clean", workspace=ws)
    r_conflict = atomic_write_text(ws / "conflict.txt", "agent-conflict", workspace=ws)
    r_created = atomic_write_text(ws / "new.txt", "agent-new", workspace=ws)
    # Simulate unchanged revert back to base
    r_unchanged = atomic_write_text(ws / "unchanged.txt", "base-unchanged", workspace=ws)

    # Owner makes a fresher edit to conflict.txt after agent's write
    (ws / "conflict.txt").write_text("owner-fresher-edit", encoding="utf-8")

    receipts = [r_clean, r_conflict, r_created, r_unchanged]
    preview = {item.path: item for item in preview_rollback(ws, manifest, receipts)}
    assert preview["clean.txt"].status == "safe"
    assert preview["clean.txt"].reason == "matches_cycle_result"
    assert preview["unchanged.txt"].status == "safe"
    assert preview["unchanged.txt"].reason == "already_at_base"
    assert preview["new.txt"].status == "safe"
    assert preview["conflict.txt"].status == "unsafe"
    assert preview["conflict.txt"].reason == "modified_externally"

    res = apply_rollback(ws, cdir, manifest, receipts)
    assert "clean.txt" in res.restored
    assert "new.txt" in res.deleted
    assert "conflict.txt" in res.conflicts
    assert (ws / "clean.txt").read_text(encoding="utf-8") == "base-clean"
    assert not (ws / "new.txt").exists()
    # Owner's fresher edit MUST NOT be overwritten
    assert (ws / "conflict.txt").read_text(encoding="utf-8") == "owner-fresher-edit"

    # Explicit resolution allows restoring conflict
    res2 = apply_rollback(ws, cdir, manifest, [r_conflict], resolutions={"conflict.txt": "restore"})
    assert res2.restored == ("conflict.txt",)
    assert (ws / "conflict.txt").read_text(encoding="utf-8") == "base-conflict"
