"""Tests for P0-2: read-only report audit (Appendix B) and honest evidence gate."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
AUTOPILOT_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "backend" / "scripts"
for p in (str(AUTOPILOT_DIR), str(SCRIPTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import audit_reports  # noqa: E402
import controller as ctrl  # noqa: E402


# --- Appendix B fixtures for audit_reports.py ---


def test_appendix_b_h_hermes_rooms_first_marker_over_quote():
    txt = (
        "AUTOPILOT_PACKAGE: H-HERMES-ROOMS\n"
        "AUTOPILOT_VERDICT: PASS\n"
        "COMPLETION: PARTIAL 9/11\n\n"
        "## Что сделано\n"
        "| `REPORT.md` | цитата LIVE: `COMPLETION: PARTIAL 4/5` |\n"
    )
    res = audit_reports.parse_completion(txt)
    assert res is not None
    assert res.done == 9
    assert res.total == 11
    assert not res.pass_by_volume
    assert not res.pass_strict


def test_appendix_b_rs_receipts_ignores_later_master_quote():
    txt = (
        "AUTOPILOT_PACKAGE: RS-RECEIPTS\n"
        "AUTOPILOT_VERDICT: PASS\n"
        "COMPLETION: DONE 10/10.\n\n"
        "## Примечание\n"
        "- COMPLETION master: PARTIAL 7/8; архив отсутствует.\n"
    )
    res = audit_reports.parse_completion(txt)
    assert res is not None
    assert res.done == 10
    assert res.total == 10
    assert res.pass_by_volume
    assert res.pass_strict


def test_appendix_b_h_subagent_tree_after_many_headings():
    txt = (
        "AUTOPILOT_PACKAGE: H-SUBAGENT-TREE\n"
        "AUTOPILOT_VERDICT: PASS\n\n"
        "## Раздел 1\nтекст\n"
        "## Раздел 2\nтекст\n"
        "## Раздел 3\n"
        "COMPLETION: DONE 9/9 (пункты задания 1–9); PARTIAL 1/1 по дополнительному e2e.\n"
    )
    res = audit_reports.parse_completion(txt)
    assert res is not None
    assert res.done == 9
    assert res.total == 9
    assert res.pass_by_volume is True
    assert res.pass_strict is False
    assert res.extra_clauses == ["PARTIAL 1/1"]


def test_appendix_b_h_cli_first_before_package_and_multiline():
    txt = (
        "Саморевизия: п. 7 PARTIAL (`COMPLETION:\n"
        "PARTIAL 9/10`).\n"
        "AUTOPILOT_PACKAGE: H-CLI-FIRST\n"
        "AUTOPILOT_VERDICT: PASS\n"
    )
    res = audit_reports.parse_completion(txt)
    assert res is not None
    assert res.done == 9
    assert res.total == 10
    assert not res.pass_by_volume
    assert not res.pass_strict


def test_appendix_b_l8_reaper_mixed_not_pass():
    txt = (
        "AUTOPILOT_PACKAGE: L8-REAPER\n"
        "AUTOPILOT_VERDICT: PASS\n"
        "COMPLETION: DONE 6/8, PARTIAL 1/8, BLOCKED 1/8.\n"
    )
    res = audit_reports.parse_completion(txt)
    assert res is not None
    assert res.done == 6
    assert res.total == 8
    assert res.partial == 1
    assert res.blocked == 1
    assert not res.pass_by_volume
    assert not res.pass_strict


def test_audit_directory_preserves_hashes(tmp_path: Path):
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "PKG-1.md").write_text("AUTOPILOT_PACKAGE: PKG-1\nCOMPLETION: DONE 3/3\n", encoding="utf-8")
    (reports / "PKG-2.md").write_text("AUTOPILOT_PACKAGE: PKG-2\nCOMPLETION: PARTIAL 2/3\n", encoding="utf-8")
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"packages": {"PKG-1": {"status": "done"}, "PKG-2": {"status": "done"}}}), encoding="utf-8")

    summary = audit_reports.audit_directory(reports, state)
    assert summary["total_reports"] == 2
    assert summary["pass_volume_count"] == 1
    assert summary["not_pass_volume"] == ["PKG-2"]
    assert summary["hashes_unchanged"] is True


# --- Honest gate & versioned evidence tests ---


def _make_worktree_with_evidence(tmp_path: Path, pkg_id: str = "H-EV", attempt_id: str = "att-1", base_sha: str = "abc1234"):
    wt = tmp_path / "wt"
    (wt / "harness" / "src").mkdir(parents=True)
    (wt / "artifacts").mkdir(parents=True)
    art1 = wt / "artifacts" / "a1.txt"
    art1.write_text("ok1\n", encoding="utf-8")
    log1 = wt / "artifacts" / "pytest.log"
    log1.write_text("1 passed\n", encoding="utf-8")

    manifest = {
        "schema_version": 1,
        "package_id": pkg_id,
        "attempt_id": attempt_id,
        "base_commit": base_sha,
        "candidate_sha": "def5678",
        "criteria": [
            {
                "id": "A1",
                "status": "passed",
                "exit_code": 0,
                "artifact_path": "artifacts/a1.txt",
                "artifact_sha256": hashlib.sha256(art1.read_bytes()).hexdigest(),
            }
        ],
        "suites": [
            {
                "suite": "harness/tests/",
                "passed": True,
                "exit_code": 0,
                "log_path": "artifacts/pytest.log",
                "log_sha256": hashlib.sha256(log1.read_bytes()).hexdigest(),
            }
        ],
    }
    pkg = {
        "id": pkg_id,
        "acceptance": ["First criterion"],
        "acceptance_ids": ["A1"],
        "tests": ["harness/tests/"],
    }
    return wt, pkg, manifest


def test_gate_accepts_complete_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    wt, pkg, manifest = _make_worktree_with_evidence(tmp_path)
    monkeypatch.setattr(ctrl, "VENV_PY", sys.executable)

    class _Proc:
        returncode = 0
        stdout = "1 passed in 0.01s\n"
        stderr = ""

    monkeypatch.setattr(ctrl, "limited", lambda cmd, cwd, timeout: _Proc())
    ok, note = ctrl.gate(
        wt, pkg, tmp_path / "ev",
        attempt_id="att-1", base_commit="abc1234", candidate_sha="def5678",
        evidence_manifest=manifest,
    )
    assert ok is True, note
    assert "evidence: schema=1 verified" in note


def test_pkg_report_blocks_old_l8_reaper(tmp_path: Path):
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "REPORT.md").write_text(
        "AUTOPILOT_PACKAGE: L8-REAPER\n"
        "AUTOPILOT_VERDICT: PASS\n"
        "COMPLETION: DONE 6/8, PARTIAL 1/8, BLOCKED 1/8.\n\n"
        "## Что сделано (по пунктам задания)\n- 6 из 8 сделано.\n\n"
        "## Полный список созданных и изменённых файлов\n- `a.py` изменён.\n\n"
        "## Точки подключения (файл, функция)\n- `a.py`: `main`.\n\n"
        "## Команды проверки и их итог\n- pytest: 6 passed.\n\n"
        "## Что не вышло и почему\n- 2 пункта не сделаны.\n",
        encoding="utf-8",
    )
    marker, verdict, _ = ctrl.pkg_report(wt, "L8-REAPER", requires_diff=False)
    assert marker is True
    assert verdict is False


def test_gate_blocks_skipped_criterion_and_replay_attempt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    wt, pkg, manifest = _make_worktree_with_evidence(tmp_path)
    monkeypatch.setattr(ctrl, "VENV_PY", sys.executable)

    # 1. Skipped criterion
    skipped = json.loads(json.dumps(manifest))
    skipped["criteria"][0]["status"] = "skipped"
    ok, note = ctrl.gate(
        wt, pkg, tmp_path / "ev1",
        attempt_id="att-1", base_commit="abc1234", candidate_sha="def5678",
        evidence_manifest=skipped,
    )
    assert ok is False
    assert "status='skipped'" in note

    # 2. Replay from another attempt_id
    ok2, note2 = ctrl.gate(
        wt, pkg, tmp_path / "ev2",
        attempt_id="att-2", base_commit="abc1234", candidate_sha="def5678",
        evidence_manifest=manifest,
    )
    assert ok2 is False
    assert "attempt_id mismatch" in note2


def test_reconcile_does_not_salvage_nonzero_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base = tmp_path / "autopilot"
    wt = tmp_path / "wt"
    (base / "logs").mkdir(parents=True)
    wt.mkdir()
    attempt_dir = base / "attempts" / "p-1"
    attempt_dir.mkdir(parents=True)
    (attempt_dir / "outcome.json").write_text(json.dumps({"exit_code": 1}), encoding="utf-8")
    (attempt_dir / "opencode.jsonl").write_text(
        json.dumps({"type": "error", "error": {"data": {"statusCode": 502}}}) + "\n", encoding="utf-8"
    )
    (wt / "REPORT.md").write_text(
        "AUTOPILOT_PACKAGE: P-1\nAUTOPILOT_VERDICT: PASS\nCOMPLETION: DONE 1/1\n"
        "## Что сделано (по пунктам задания)\n- готово полностью.\n"
        "## Полный список созданных и изменённых файлов\n- `a.py` изменён.\n"
        "## Точки подключения (файл, функция)\n- `a.py`: `f`.\n"
        "## Команды проверки и их итог\n- pytest: 1 passed.\n"
        "## Что не вышло и почему\n- ничего, всё сделано.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ctrl, "BASE", base)
    monkeypatch.setattr(ctrl, "LOGS", base / "logs")
    monkeypatch.setattr(ctrl, "pid_alive", lambda pid: False)
    state = {
        "running": {
            "id": "P-1",
            "attempt_id": "p-1",
            "worktree": str(wt),
            "base_commit": "abc1234",
            "outcome": str(attempt_dir / "outcome.json"),
            "log": str(attempt_dir / "opencode.jsonl"),
            "pid": 99999999,
        },
        "packages": {"P-1": {"attempts": 0}},
    }
    res = ctrl.reconcile(state, [{"id": "P-1", "requires_diff": False}])
    assert res == "P-1: hold_unknown"


def test_p1_3_controller_has_no_global_ignore_or_k_and_blocks_expired_quarantine():
    src = (AUTOPILOT_DIR / "controller.py").read_text(encoding="utf-8")
    assert "--ignore=" not in src
    assert "--ignore-glob=" not in src

    ok, flags, _ = ctrl.resolve_quarantine(
        {"quarantine": [{"test_id": "tests/a.py::test_x", "reason": "missing fixture", "owner": "qa", "expires_at": "2099-01-01"}]},
        today="2026-11-29",
    )
    assert ok is True
    assert flags == ["--deselect", "tests/a.py::test_x"]

    ok_exp, _, notes_exp = ctrl.resolve_quarantine(
        {"quarantine": [{"test_id": "tests/a.py::test_x", "reason": "old", "owner": "qa", "expires_at": "2026-11-01"}]},
        today="2026-11-29",
    )
    assert ok_exp is False
    assert "quarantine expired" in notes_exp[0]
