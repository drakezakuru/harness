"""Offline Phase 1 CLI artifact contracts; all data is synthetic and temporary."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from sqwidix.atomic_write import atomic_write_bytes, sha256_bytes
from sqwidix.cli import main
from sqwidix.cycle import CycleRegistry, EventLedger, GlobalCycleRegistry
from sqwidix.port import ToolError
from sqwidix.write_journal import WriteHook, WriteJournal


def command(*args: str) -> tuple[int, dict]:
    output = io.StringIO()
    code = main([*args, "--json"], stdout=output, stderr=io.StringIO())
    return code, json.loads(output.getvalue())


def locations(workspace: Path, state: Path, cycle: str = "c1") -> list[str]:
    return ["--workspace", str(workspace), "--state-dir", str(state), "--cycle", cycle]


def write(workspace: Path, journal: WriteJournal, relative: str, content: bytes) -> None:
    path = workspace / relative
    before = sha256_bytes(path.read_bytes()) if path.exists() else None
    row = journal.record_before(relative, before_sha256=before, step=1)
    path.write_bytes(content)
    journal.record_after(row.write_seq, relative, after_sha256=sha256_bytes(content), step=1)


def test_rewind_restores_second_durable_write_and_rejects_stale_preview(tmp_path: Path) -> None:
    workspace, state = tmp_path / "project", tmp_path / "state"
    workspace.mkdir()
    target = workspace / "story.txt"
    target.write_bytes(b"baseline")
    opts = locations(workspace, state)
    assert command("cycle", "snapshot", *opts)[0] == 0
    registry = CycleRegistry(workspace, state_dir=state)
    journal = WriteJournal(registry.cycle_dir("c1"), authority=registry.write_authority("c1"))
    for step, text in enumerate((b"first", b"second", b"third"), 1):
        atomic_write_bytes(Path("story.txt"), text, workspace=workspace,
                           transaction=lambda rel, raw, mode, result, result_mode, identity:
                           journal.transaction(rel, raw, mode, result, result_mode, identity, step=step))
    rc, points = command("cycle", "rewind-points", *opts)
    assert rc == 0 and [item["targetWriteSeq"] for item in points["points"]] == [0, 1, 2, 3]
    rc, preview = command("cycle", "rollback", *opts, "--target-write-seq", "2")
    assert rc == 0 and preview["targetWriteSeq"] == 2
    token = preview["previewToken"]
    for wrong in ("1", "0"):
        rc, _ = command("cycle", "rollback", *opts, "--target-write-seq", wrong, "--apply", "--preview-token", token)
        assert rc != 0 and target.read_bytes() == b"third"
    target.write_bytes(b"user edit after preview")
    rc, _ = command("cycle", "rollback", *opts, "--target-write-seq", "2", "--apply", "--preview-token", token)
    assert rc != 0 and target.read_bytes() == b"user edit after preview"
    target.write_bytes(b"third")
    rc, fresh = command("cycle", "rollback", *opts, "--target-write-seq", "2")
    assert rc == 0
    rc, applied = command("cycle", "rollback", *opts, "--target-write-seq", "2", "--apply", "--preview-token", fresh["previewToken"])
    assert rc == 0 and applied["restored"] == ["story.txt"] and target.read_bytes() == b"second"


def test_cli_three_way_rollback_does_not_force_stale_preview(tmp_path: Path) -> None:
    workspace, state = tmp_path / "project", tmp_path / "state"
    workspace.mkdir()
    for rel in ("safe.txt", "externally.txt", "unselected.txt", "unlogged.txt"):
        (workspace / rel).write_bytes(b"baseline")
    opts = locations(workspace, state)
    assert command("cycle", "snapshot", *opts)[0] == 0
    cycle_dir = CycleRegistry(workspace, state_dir=state).cycle_dir("c1")
    journal = WriteJournal(cycle_dir)
    for rel in ("safe.txt", "externally.txt", "unselected.txt", "created.txt"):
        write(workspace, journal, rel, b"agent")
    (workspace / "externally.txt").write_bytes(b"owner reviewed")
    (workspace / "unlogged.txt").write_bytes(b"owner unlogged")
    rc, diff = command("cycle", "diff", *opts)
    assert rc == 0
    assert {entry["path"]: entry["status"] for entry in diff["entries"]} == {
        "safe.txt": "modified", "externally.txt": "modified", "unselected.txt": "modified",
        "created.txt": "added", "unlogged.txt": "modified",
    }
    rc, preview = command("cycle", "rollback", *opts)
    assert rc == 0 and preview["type"] == "cycle.rollbackPreview"
    reviewed = {item["path"]: item for item in preview["entries"]}
    assert reviewed["safe.txt"]["status"] == "safe"
    assert reviewed["externally.txt"]["status"] == "unsafe"
    assert reviewed["externally.txt"]["current_sha256"] == sha256_bytes(b"owner reviewed")
    (workspace / "externally.txt").write_bytes(b"owner fresher")
    (workspace / "unselected.txt").write_bytes(b"owner after safe preview")

    rc, result = command(
        "cycle", "rollback", *opts, "--apply",
        "--resolutions-json", '{"externally.txt":"revert_agent"}',
        "--expected-current-json", json.dumps({"externally.txt": reviewed["externally.txt"]["current_sha256"]}),
    )
    assert rc == 3 and result["type"] == "cycle.rollback"
    assert set(result["applied"]) == {"safe.txt", "created.txt"}
    assert set(result["conflicts"]) == {"externally.txt", "unselected.txt"}
    assert (workspace / "safe.txt").read_bytes() == b"baseline"
    assert not (workspace / "created.txt").exists()
    assert (workspace / "unlogged.txt").read_bytes() == b"owner unlogged"
    assert (workspace / "externally.txt").read_bytes() == b"owner fresher"

    rc, unresolved = command("cycle", "rollback", *opts, "--apply", "--path", "externally.txt",
                             "--resolutions-json", '{"externally.txt":"revert_agent"}')
    assert rc == 3 and unresolved["conflicts"] == ["externally.txt"]
    rc, fixed = command(
        "cycle", "rollback", *opts, "--apply", "--path", "externally.txt",
        "--resolutions-json", '{"externally.txt":"revert_agent"}',
        "--expected-current-json", json.dumps({"externally.txt": sha256_bytes(b"owner fresher")}),
    )
    assert rc == 0 and fixed["restored"] == ["externally.txt"]
    assert (workspace / "externally.txt").read_bytes() == b"baseline"


def test_legacy_diff_only_and_historical_boundary_fails_explicitly(tmp_path: Path) -> None:
    workspace, state = tmp_path / "project", tmp_path / "state"
    workspace.mkdir()
    opts = locations(workspace, state)
    cdir = CycleRegistry(workspace, state_dir=state).cycle_dir("c1")
    cdir.mkdir(parents=True)
    rc, error = command("cycle", "diff", *opts)
    assert rc == 2 and error["code"] == "cycle_not_found"
    (workspace / "a.txt").write_bytes(b"keep")
    data = {"files": {"a.txt": {"sha256": "abc", "blob": "blob_1.dat"}, "../escape": {"sha256": "abc"}}}
    (cdir / "manifest.json").write_text(json.dumps(data), encoding="utf-8")
    rc, diff = command("cycle", "diff", *opts)
    assert rc == 0
    assert [(item["path"], item["status"]) for item in diff["entries"]] == [("a.txt", "modified")]
    rc, error = command("cycle", "rollback", *opts, "--apply")
    assert rc == 2 and error["code"] == "rollback_requires_journal"
    rc, error = command("cycle", "rollback", *opts, "--target-write-seq", "3")
    assert rc == 2 and error["code"] == "unsupported_target_write_seq"
    assert (workspace / "a.txt").read_bytes() == b"keep"


def test_corrupt_blob_and_interrupted_write_fail_closed(tmp_path: Path) -> None:
    workspace, state = tmp_path / "project", tmp_path / "state"
    workspace.mkdir()
    (workspace / "bad.txt").write_bytes(b"baseline")
    opts = locations(workspace, state)
    assert command("cycle", "snapshot", *opts)[0] == 0
    cdir = CycleRegistry(workspace, state_dir=state).cycle_dir("c1")
    journal = WriteJournal(cdir)
    write(workspace, journal, "bad.txt", b"agent")
    journal.record_before("partial.txt", before_sha256=None, step=2)
    (workspace / "partial.txt").write_bytes(b"unknown")
    (cdir / "blobs" / f"{sha256_bytes(b'baseline')}.blob").write_bytes(b"tampered")
    rc, result = command("cycle", "rollback", *opts, "--apply")
    assert rc == 3 and set(result["conflicts"]) == {"bad.txt", "partial.txt"}
    assert result["applied"] == []
    assert (workspace / "bad.txt").read_bytes() == b"agent"
    assert (workspace / "partial.txt").read_bytes() == b"unknown"


@pytest.mark.parametrize("limit,error", [({"max_bytes": 5}, "byte quota"), ({"max_blobs": 1}, "blob quota"), ({}, "ENOSPC")])
def test_rewind_storage_rejects_unaffordable_write_before_mutating_project(tmp_path: Path, monkeypatch, limit, error) -> None:
    workspace = tmp_path / "project"
    workspace.mkdir()
    target = workspace / "message.txt"
    target.write_bytes(b"before")
    journal = WriteJournal(tmp_path / "cycle", **limit)
    if error == "ENOSPC":
        monkeypatch.setattr(os, "statvfs", lambda _: SimpleNamespace(f_bavail=0, f_frsize=4096, f_files=0))
    with pytest.raises(ToolError, match=error):
        WriteHook(journal, workspace).execute_write("message.txt", b"after", step=1)
    assert target.read_bytes() == b"before"
    assert journal.records == () and not journal.path.exists()
    assert not (journal.journal_dir / "versions").exists()


def test_rewind_storage_recovers_intent_only_if_the_original_is_still_present(tmp_path: Path) -> None:
    workspace = tmp_path / "project"
    workspace.mkdir()
    target = workspace / "message.txt"
    target.write_bytes(b"before")
    journal = WriteJournal(tmp_path / "cycle")

    def interrupt(phase: str, _sequence: int) -> None:
        if phase == "before_write":
            raise RuntimeError("fixture interruption")

    with pytest.raises(RuntimeError, match="fixture interruption"):
        WriteHook(journal, workspace, checkpoint_cb=interrupt).execute_write("message.txt", b"after", step=1)
    reopened = WriteJournal(journal.journal_dir)
    assert [row.phase for row in reopened.records] == ["before"]
    reopened.recover(workspace)
    assert [row.phase for row in reopened.records] == ["before", "aborted"]
    assert target.read_bytes() == b"before"
    assert WriteHook(reopened, workspace).execute_write("message.txt", b"after", step=2) == 2
    assert target.read_bytes() == b"after"


def test_readonly_cli_report_and_diagnostics_are_outside_and_curated(tmp_path: Path) -> None:
    workspace, state = tmp_path / "project", tmp_path / "state"
    workspace.mkdir()
    (workspace / "visible.txt").write_bytes(b"baseline")
    opts = locations(workspace, state)
    assert command("cycle", "snapshot", *opts, "--read-only")[0] == 0
    assert set(path.name for path in workspace.iterdir()) == {"visible.txt"}
    cdir = CycleRegistry(workspace, state_dir=state, read_only=True).cycle_dir("c1")
    ledger = EventLedger(cdir)
    ledger.emit({"event": "step", "cycle": "c1", "note": "discard raw step note"})
    ledger.emit({"event": "stage.finished", "cycle": "c1", "files": [".env", "visible.txt", "../no"]})
    synthetic_key = "sk-" + "1234567890" * 2
    ledger.emit({"event": "finished", "cycle": "c1", "summary": f"result <script> {synthetic_key}"})
    rc, report = command("cycle", "export", *opts, "--format", "json")
    assert rc == 0 and json.loads(report["content"])["files"] == ["visible.txt"]
    assert "sk-123" not in report["content"] and "<script>" not in report["content"]
    rc, diagnostics = command("diagnostics", *opts)
    assert rc == 0 and diagnostics["redacted"] is True
    bundle = Path(diagnostics["path"])
    assert bundle.is_relative_to(state) and bundle.stat().st_mode & 0o777 == 0o600
    assert "discard raw step note" not in bundle.read_text(encoding="utf-8")
    assert json.loads(bundle.read_text(encoding="utf-8"))["events"][-1]["event"] == "finished"
    link = tmp_path / "redirect"
    link.symlink_to(workspace, target_is_directory=True)
    assert command("cycle", "export", *opts, "--output", str(link / "export.md"))[0] != 0
    assert command("diagnostics", *opts, "--output", str(link / "diag.json"))[0] != 0
    assert set(path.name for path in workspace.iterdir()) == {"visible.txt"}


def test_cli_lists_and_requests_cooperative_stop_without_os_kill(tmp_path: Path, monkeypatch) -> None:
    import os

    def unexpected_kill(*args) -> None:
        raise AssertionError("registry must not signal a PID")

    monkeypatch.setattr(os, "kill", unexpected_kill)
    workspace, state = tmp_path / "project", tmp_path / "state"
    workspace.mkdir()
    reg = CycleRegistry(workspace, state_dir=state)
    token, _ = reg.claim("c1", "s1")
    global_registry = GlobalCycleRegistry(state)
    try:
        global_registry.register(token)
        rc, listing = command("cycle", "ls", "--state-dir", str(state))
        assert rc == 0 and listing["cycles"][0]["folder_token"] == token.folder_token
        assert "owner_nonce" not in listing["cycles"][0]
        rc, requests = command("cycle", "stop-all", "--state-dir", str(state))
        assert rc == 0 and requests == {"type": "cycle.stopAll", "count": 1, "cycles": ["c1"]}
        assert global_registry.is_stop_signaled(global_registry.stop_signal_path(token), token=token)
        assert global_registry.list_active()[0]["status"] == "stopping"
    finally:
        global_registry.unregister(token.cycle_id, owner_nonce=token.owner_nonce)
        reg.release(token)


_REJECT_HEAVY_IMPORTS = """
import runpy
import sys

class RejectHeavyImports:
    def find_spec(self, fullname, path=None, target=None):
        for namespace in ("harness", "sqwidix"):
            for module in ("client_session", "owner_client", "loop", "tui"):
                prefix = namespace + "." + module
                if fullname == prefix or fullname.startswith(prefix + "."):
                    raise AssertionError(f"unexpected import: {fullname}")

sys.meta_path.insert(0, RejectHeavyImports())
module = sys.argv.pop(1)
runpy.run_module(module, run_name="__main__", alter_sys=True)
"""


def _module_cli(tmp_path: Path, *args: str, module: str = "sqwidix.cli", deny_heavy=False, full=False):
    source = Path(__file__).resolve().parents[1] / "src"
    if deny_heavy:
        entry = ["-c", _REJECT_HEAVY_IMPORTS, module]
    elif full:
        entry = ["-c", "from sqwidix.cli import main; raise SystemExit(main())"]
    else:
        entry = ["-m", module]
    env = {**os.environ, "PYTHONPATH": str(source), "HOME": str(tmp_path)}
    env.pop("PYTHONHOME", None)
    return subprocess.run([sys.executable, "-B", "-s", *entry, *args], cwd=tmp_path, env=env,
                          input=b"", capture_output=True, timeout=20)


@pytest.mark.parametrize("module", ["sqwidix.cli", "harness.cli"])
def test_module_cycle_artifacts_do_not_import_owner_or_loop(tmp_path: Path, module: str) -> None:
    workspace, state = tmp_path / "project", tmp_path / "state"
    workspace.mkdir()
    target = workspace / "story.txt"
    target.write_bytes(b"before")
    opts = locations(workspace, state)
    assert command("cycle", "snapshot", *opts)[0] == 0
    registry = CycleRegistry(workspace, state_dir=state)
    cycle_dir = registry.cycle_dir("c1")
    journal = WriteJournal(cycle_dir, authority=registry.write_authority("c1"))
    atomic_write_bytes(Path("story.txt"), b"after", workspace=workspace,
                       transaction=lambda rel, raw, mode, result, result_mode, identity:
                       journal.transaction(rel, raw, mode, result, result_mode, identity, step=1))
    ledger = EventLedger(cycle_dir)
    ledger.emit({"event": "finished", "cycle": "c1", "summary": "fixture"})
    for fmt in ("json", "markdown"):
        expected = _module_cli(tmp_path, "cycle", "export", *opts, "--format", fmt, "--json", full=True)
        dest = state / f"cycle.{fmt}"
        actual = _module_cli(tmp_path, "cycle", "export", *opts, "--format", fmt, "--json", "-o", str(dest),
                             module=module, deny_heavy=True)
        assert actual.returncode == expected.returncode == 0, actual.stderr
        assert actual.stdout == expected.stdout
        assert dest.read_bytes() == json.loads(actual.stdout)["content"].encode()
        assert dest.stat().st_mode & 0o777 == 0o600
        if fmt == "markdown":
            plain = _module_cli(tmp_path, "cycle", "export", *opts, module=module, deny_heavy=True)
            assert plain.returncode == 0 and plain.stdout == dest.read_bytes()
    result = _module_cli(tmp_path, "cycle", "rewind-points", *opts, "--json", module=module, deny_heavy=True)
    assert result.returncode == 0, result.stderr
    assert [p["targetWriteSeq"] for p in json.loads(result.stdout)["points"]] == [0, 1]
    assert target.read_bytes() == b"after"
    missing = _module_cli(tmp_path, "cycle", "export", *locations(workspace, state, "missing"), "--json",
                          module=module, deny_heavy=True)
    assert missing.returncode == 2, missing.stderr
    assert json.loads(missing.stdout)["code"] == "cycle_not_found"


@pytest.mark.parametrize("args", [
    ("cycle", "export", "--help"), ("cycle", "rewind-points", "--help"), ("cycle", "--help"),
    ("cycle", "export"), ("cycle", "export", "--cycle", "x", "--format", "unknown"),
    ("cycle", "rewind-points", "--cycle", "x", "--unknown"),
])
def test_module_cycle_help_and_usage_match_full_cli(tmp_path: Path, args) -> None:
    expected = _module_cli(tmp_path, *args, full=True)
    actual = _module_cli(tmp_path, *args)
    assert (actual.returncode, actual.stdout, actual.stderr) == (expected.returncode, expected.stdout, expected.stderr)
