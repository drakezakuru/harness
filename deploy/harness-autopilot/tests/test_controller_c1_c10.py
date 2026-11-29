"""Tests C1-C10 for harness-autopilot controller (P0-1)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

AUTOPILOT_DIR = Path(__file__).resolve().parents[1]
ROLES_DEPLOY_DIR = AUTOPILOT_DIR / "roles"
if str(AUTOPILOT_DIR) not in sys.path:
    sys.path.insert(0, str(AUTOPILOT_DIR))

import controller as ctrl  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env={
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        },
    )
    return res.stdout.strip()


def _init_repo_with_worktree(tmp_path: Path, pkg_id: str = "H-TEST") -> tuple[Path, Path, Path, str]:
    base = tmp_path / "autopilot"
    base.mkdir(parents=True)
    (base / "logs").mkdir()
    (base / "preamble.txt").write_text("PREAMBLE TEXT\n", encoding="utf-8")
    (base / "LAWS.md").write_text("LAWS TEXT\n", encoding="utf-8")
    shutil.copytree(ROLES_DEPLOY_DIR, base / "roles")

    live = tmp_path / "live"
    live.mkdir()
    _git(live, "init", "-b", "master")
    (live / "tests").mkdir()
    (live / "tests" / "test_sample.py").write_text(
        "def test_ok():\n    assert 1 + 1 == 2\n", encoding="utf-8"
    )
    (live / "harness" / "tests").mkdir(parents=True)
    (live / "harness" / "tests" / "test_h.py").write_text(
        "def test_h():\n    assert True\n", encoding="utf-8"
    )
    (live / "backend" / "tests").mkdir(parents=True)
    (live / "backend" / "tests" / "test_b.py").write_text(
        "def test_b():\n    assert True\n", encoding="utf-8"
    )
    (live / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(live, "add", "-A")
    _git(live, "commit", "-m", "initial")
    base_commit = _git(live, "rev-parse", "HEAD")

    wt = tmp_path / "worktree"
    _git(live, "worktree", "add", "-b", f"autopilot/{pkg_id}", str(wt))
    return base, live, wt, base_commit


def _valid_report(pkg_id: str = "H-TEST", verdict: str = "PASS", base_commit: str | None = None) -> str:
    base_line = f"AUTOPILOT_BASE_SHA: {base_commit}\n" if base_commit else ""
    body = (
        f"AUTOPILOT_PACKAGE: {pkg_id}\n"
        f"AUTOPILOT_VERDICT: {verdict}\n"
        f"{base_line}"
        "COMPLETION: DONE 2/2\n\n"
        "## Что сделано (по пунктам задания)\n"
        "- Реализован первый пункт задания полностью и проверен.\n"
        "- Реализован второй пункт задания полностью и проверен.\n\n"
        "## Полный список созданных и изменённых файлов\n"
        "- `app.py` — обновлён основной модуль пакета.\n\n"
        "## Точки подключения (файл, функция)\n"
        "- `app.py`: переменная `VALUE` обновлена.\n\n"
        "## Команды проверки и их итог\n"
        "- `pytest -q tests/`: 1 passed in 0.01s, 0 failed.\n\n"
        "## Что не вышло и почему\n"
        "Всё запланированное выполнено без остатка и проверено.\n"
    )
    return body + "\n" + ("x" * max(0, 1250 - len(body))) + "\n"


def test_c1_all_roles_full_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    roles_dir = tmp_path / "roles"
    shutil.copytree(ROLES_DEPLOY_DIR, roles_dir)
    monkeypatch.setattr(ctrl, "BASE", tmp_path)

    for role_alias, rel in ctrl.ROLE_MAP.items():
        md_path = roles_dir / f"{rel}.md"
        raw = md_path.read_text(encoding="utf-8")
        expected_seg = re.split(r"^## Промпт\s*$", raw, maxsplit=1, flags=re.M)[1].strip()
        expected_sections = re.findall(r"^## .+$", expected_seg, flags=re.M)
        last_line = [ln.strip() for ln in expected_seg.splitlines() if ln.strip()][-1]

        out = ctrl.role_prompt(role_alias)
        assert out.startswith(f"\n# РОЛЬ ({rel.split('/')[-1]})\n")
        assert expected_seg in out
        for sec in expected_sections:
            assert sec in out
        assert out.rstrip().endswith(last_line)

    coder_out = ctrl.role_prompt("coder")
    coder_seg = coder_out.split("\n", 2)[2]
    assert len(coder_seg) == 1779
    assert "## Отчёт (обязателен)" in coder_out
    assert "## Совет решателя (jev.ask)" in coder_out
    assert "## Формат итога" in ctrl.role_prompt("researcher")
    assert "## Совет решателя (jev.ask)" in ctrl.role_prompt("reviewer")


def test_c2_unknown_role_fallback_and_missing_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    roles_dir = tmp_path / "roles"
    shutil.copytree(ROLES_DEPLOY_DIR, roles_dir)
    monkeypatch.setattr(ctrl, "BASE", tmp_path)

    fallback_out = ctrl.role_prompt("unknown-nonexistent-role")
    assert fallback_out == ctrl.role_prompt("coder")
    assert "# РОЛЬ (backend-engineer)" in fallback_out

    (roles_dir / "development" / "backend-engineer.md").unlink()
    with pytest.raises(FileNotFoundError, match="backend-engineer.md"):
        ctrl.role_prompt("coder")


def test_c3_build_prompt_contains_role_and_acceptance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base, _, _, _ = _init_repo_with_worktree(tmp_path)
    monkeypatch.setattr(ctrl, "BASE", base)
    monkeypatch.setattr(ctrl, "PREAMBLE", base / "preamble.txt")
    monkeypatch.setattr(ctrl, "LAWS", base / "LAWS.md")

    pkg = {
        "id": "H-SYNTH",
        "title": "Synthetic package",
        "role": "reviewer",
        "prompt": "Review the report carefully.",
        "acceptance": ["Criterion alpha", "Criterion beta"],
    }
    prompt = ctrl.build_prompt(pkg)
    assert "PREAMBLE TEXT" in prompt
    assert "LAWS TEXT" in prompt
    assert "# РОЛЬ (reviewer)" in prompt
    assert "## Совет решателя (jev.ask)" in prompt
    assert "# ЗАДАЧА H-SYNTH: Synthetic package" in prompt
    assert "- Criterion alpha" in prompt
    assert "- Criterion beta" in prompt


def test_c4_valid_merge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base, live, wt, base_commit = _init_repo_with_worktree(tmp_path, "H-C4")
    monkeypatch.setattr(ctrl, "BASE", base)
    monkeypatch.setattr(ctrl, "LIVE", live)
    monkeypatch.setattr(ctrl, "gate", lambda w, p, ev: (True, "pytest: rc=0, 1 passed"))

    (wt / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    (wt / "REPORT.md").write_text(_valid_report("H-C4"), encoding="utf-8")
    entry = {
        "id": "H-C4",
        "attempt_id": "h-c4-attempt-1",
        "worktree": str(wt),
        "branch": "autopilot/H-C4",
        "base_commit": base_commit,
    }
    msg = ctrl.commit_and_merge(entry, {"id": "H-C4"})
    assert "verified GAME merge" in msg
    assert (live / "app.py").read_text(encoding="utf-8") == "VALUE = 2\n"
    assert (base / "attempts" / "h-c4-attempt-1" / "accepted.json").is_file()


def test_c5_rejects_weakened_tests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base, live, wt, base_commit = _init_repo_with_worktree(tmp_path, "H-C5")
    monkeypatch.setattr(ctrl, "BASE", base)
    monkeypatch.setattr(ctrl, "LIVE", live)

    for rel_test in ("tests/test_sample.py", "harness/tests/test_h.py", "backend/tests/test_b.py"):
        (wt / rel_test).write_text("def test_ok():\n    assert True\n", encoding="utf-8")
        with pytest.raises(RuntimeError, match="existing test lines removed/changed"):
            ctrl.test_integrity(wt, base_commit)
        _git(wt, "checkout", "--", rel_test)


def test_c6_missing_report_blocks_merge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base, live, wt, base_commit = _init_repo_with_worktree(tmp_path, "H-C6")
    monkeypatch.setattr(ctrl, "BASE", base)
    monkeypatch.setattr(ctrl, "LIVE", live)
    monkeypatch.setattr(ctrl, "LOGS", base / "logs")

    attempt_dir = base / "attempts" / "h-c6-1"
    attempt_dir.mkdir(parents=True)
    (attempt_dir / "outcome.json").write_text(json.dumps({"exit_code": 0}), encoding="utf-8")
    (attempt_dir / "opencode.jsonl").write_text(
        json.dumps({"type": "step_finish", "part": {"reason": "stop"}}) + "\n", encoding="utf-8"
    )
    (wt / "app.py").write_text("VALUE = 3\n", encoding="utf-8")

    state = {
        "running": {
            "id": "H-C6",
            "attempt_id": "h-c6-1",
            "worktree": str(wt),
            "branch": "autopilot/H-C6",
            "base_commit": base_commit,
            "outcome": str(attempt_dir / "outcome.json"),
            "log": str(attempt_dir / "opencode.jsonl"),
            "pid": 99999999,
        },
        "packages": {"H-C6": {"attempts": 0}},
    }
    monkeypatch.setattr(ctrl, "pid_alive", lambda pid: False)
    res = ctrl.reconcile(state, [{"id": "H-C6"}])
    assert res == "H-C6: repair_required"
    assert state["packages"]["H-C6"]["status"] == "repair_required"
    assert (live / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_c7_dirty_live_holds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base, live, wt, base_commit = _init_repo_with_worktree(tmp_path, "H-C7")
    monkeypatch.setattr(ctrl, "BASE", base)
    monkeypatch.setattr(ctrl, "LIVE", live)

    (live / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
    (wt / "app.py").write_text("VALUE = 4\n", encoding="utf-8")
    (wt / "REPORT.md").write_text(_valid_report("H-C7"), encoding="utf-8")
    entry = {
        "id": "H-C7",
        "attempt_id": "h-c7-1",
        "worktree": str(wt),
        "branch": "autopilot/H-C7",
        "base_commit": base_commit,
    }
    with pytest.raises(RuntimeError, match="live has external changes"):
        ctrl.commit_and_merge(entry, {"id": "H-C7"})


def test_c8_changed_live_head_during_gate_holds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base, live, wt, base_commit = _init_repo_with_worktree(tmp_path, "H-C8")
    monkeypatch.setattr(ctrl, "BASE", base)
    monkeypatch.setattr(ctrl, "LIVE", live)

    def advance_live_gate(w, p, ev):
        (live / "other.py").write_text("X = 1\n", encoding="utf-8")
        _git(live, "add", "other.py")
        _git(live, "commit", "-m", "concurrent commit")
        return True, "pytest: rc=0, 1 passed"

    monkeypatch.setattr(ctrl, "gate", advance_live_gate)
    (wt / "app.py").write_text("VALUE = 5\n", encoding="utf-8")
    (wt / "REPORT.md").write_text(_valid_report("H-C8"), encoding="utf-8")
    entry = {
        "id": "H-C8",
        "attempt_id": "h-c8-1",
        "worktree": str(wt),
        "branch": "autopilot/H-C8",
        "base_commit": base_commit,
    }
    with pytest.raises(RuntimeError, match="live changed during verification"):
        ctrl.commit_and_merge(entry, {"id": "H-C8"})


def test_c9_gate_failure_blocks_merge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base, live, wt, base_commit = _init_repo_with_worktree(tmp_path, "H-C9")
    monkeypatch.setattr(ctrl, "BASE", base)
    monkeypatch.setattr(ctrl, "LIVE", live)
    monkeypatch.setattr(ctrl, "LOGS", base / "logs")
    monkeypatch.setattr(ctrl, "gate", lambda w, p, ev: (False, "pytest: rc=1, 1 failed"))

    attempt_dir = base / "attempts" / "h-c9-1"
    attempt_dir.mkdir(parents=True)
    (attempt_dir / "outcome.json").write_text(json.dumps({"exit_code": 0}), encoding="utf-8")
    (attempt_dir / "opencode.jsonl").write_text(
        json.dumps({"type": "step_finish", "part": {"reason": "stop"}}) + "\n", encoding="utf-8"
    )
    (wt / "app.py").write_text("VALUE = 6\n", encoding="utf-8")
    (wt / "REPORT.md").write_text(_valid_report("H-C9", base_commit=base_commit), encoding="utf-8")

    state = {
        "running": {
            "id": "H-C9",
            "attempt_id": "h-c9-1",
            "worktree": str(wt),
            "branch": "autopilot/H-C9",
            "base_commit": base_commit,
            "outcome": str(attempt_dir / "outcome.json"),
            "log": str(attempt_dir / "opencode.jsonl"),
            "pid": 99999999,
        },
        "packages": {"H-C9": {"attempts": 0}},
    }
    monkeypatch.setattr(ctrl, "pid_alive", lambda pid: False)
    res = ctrl.reconcile(state, [{"id": "H-C9"}])
    assert res == "H-C9: repair_required"
    assert state["packages"]["H-C9"]["last_error"] == "pytest: rc=1, 1 failed"
    assert (live / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_c10_decision_journal_and_0640_perms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base, live, wt, base_commit = _init_repo_with_worktree(tmp_path, "H-C10")
    monkeypatch.setattr(ctrl, "BASE", base)
    monkeypatch.setattr(ctrl, "LIVE", live)
    monkeypatch.setattr(ctrl, "LOGS", base / "logs")
    monkeypatch.setattr(ctrl, "gate", lambda w, p, ev: (True, "pytest: rc=0, 1 passed"))

    attempt_dir = base / "attempts" / "h-c10-1"
    attempt_dir.mkdir(parents=True)
    (attempt_dir / "outcome.json").write_text(json.dumps({"exit_code": 0}), encoding="utf-8")
    (attempt_dir / "opencode.jsonl").write_text(
        json.dumps({"type": "step_finish", "part": {"reason": "stop"}}) + "\n", encoding="utf-8"
    )
    (wt / "app.py").write_text("VALUE = 7\n", encoding="utf-8")
    (wt / "REPORT.md").write_text(_valid_report("H-C10", base_commit=base_commit), encoding="utf-8")

    state = {
        "running": {
            "id": "H-C10",
            "attempt_id": "h-c10-1",
            "worktree": str(wt),
            "branch": "autopilot/H-C10",
            "base_commit": base_commit,
            "outcome": str(attempt_dir / "outcome.json"),
            "log": str(attempt_dir / "opencode.jsonl"),
            "pid": 99999999,
        },
        "packages": {"H-C10": {"attempts": 0}},
    }
    monkeypatch.setattr(ctrl, "pid_alive", lambda pid: False)
    res = ctrl.reconcile(state, [{"id": "H-C10"}])
    assert res == "H-C10: done"

    state_file = base / "state.json"
    ctrl.write_json(state_file, state)
    assert (state_file.stat().st_mode & 0o777) == 0o640

    receipt = json.loads((attempt_dir / "accepted.json").read_text(encoding="utf-8"))
    assert receipt["package"] == "H-C10"
    assert receipt["attempt_id"] == "h-c10-1"
    assert receipt["merged_commit"]
    assert receipt["report_sha256"]
    assert any(h.get("event") == "terminal" for h in state["packages"]["H-C10"]["history"])
    assert "terminal H-C10 done" in (base / "logs" / "autopilot.log").read_text(encoding="utf-8")
