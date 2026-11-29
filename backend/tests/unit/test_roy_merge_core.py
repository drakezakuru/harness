"""Приёмка a14-merge-core: dry-run, красный тестовый гейт, откат по сохранённому SHA.

Проверяются три обязательных свойства:
- dry-run показывает mergeable/conflict и тесты, не меняя HEAD;
- красный unit/integration-тест блокирует мерж и переводит волну в `failed`;
- CLI-откат возвращает ветку к `base_sha` до мержа.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime

import pytest
from test_qa_scratch import (
    local_scratch,  # noqa: F401 — explicit fixture shared by direct Git tests
)

from swarmdeck.services import roy_integrator, roy_master, roy_test_gate, roy_waves_cli

pytestmark = pytest.mark.usefixtures("local_scratch")

GREEN = [sys.executable, "-c", "print('ok')"]
RED = [sys.executable, "-c", "raise SystemExit(1)"]


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def make_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    (repo / "base.txt").write_text("base\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "base")
    return repo


def make_branch(repo, name, files):
    git(repo, "checkout", "-b", name, "main")
    for path, content in files.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    git(repo, "add", ".")
    git(repo, "commit", "-m", name)
    git(repo, "checkout", "main")


def head(repo):
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def candidate(job_id, branch, *, age=0):
    return roy_integrator.BranchCandidate(
        job_id=job_id,
        branch=branch,
        submitted_at=datetime(2026, 10, 19, tzinfo=UTC).replace(minute=age),
    )


def test_dry_run_reports_mergeable_and_conflict_without_moving_head(tmp_path):
    repo = make_repo(tmp_path)
    make_branch(repo, "roy/a", {"a.txt": "a\n"})
    make_branch(repo, "roy/b", {"same.txt": "b\n"})
    make_branch(repo, "roy/c", {"same.txt": "c\n"})
    before = head(repo)

    result = roy_integrator.integrate_branches(
        str(repo),
        "main",
        [candidate("a", "roy/a"), candidate("b", "roy/b"), candidate("c", "roy/c", age=1)],
        [GREEN],
        dry_run=True,
    )

    statuses = {outcome.job_id: outcome.status for outcome in result.outcomes}
    assert statuses["a"] == roy_integrator.DRY_RUN_MERGEABLE
    assert statuses["b"] == roy_integrator.DRY_RUN_MERGEABLE
    assert statuses["c"] == roy_integrator.CONFLICT
    assert all(outcome.tests[0]["passed"] for outcome in result.outcomes if outcome.tests)
    assert result.before_sha == result.after_sha == before == head(repo)
    assert not (repo / "a.txt").exists() and not (repo / "same.txt").exists()


def test_red_gate_blocks_merge_and_marks_wave_failed(tmp_path):
    repo = make_repo(tmp_path)
    make_branch(repo, "roy/a", {"a.txt": "a\n"})
    state = tmp_path / "state"
    wave = roy_master.register_wave(state, name="волна", agents=["roy-a"])
    before = head(repo)

    result = roy_test_gate.integrate_with_gate(
        state,
        wave.wave_id,
        str(repo),
        "main",
        [candidate("a", "roy/a")],
        commands=[RED],
    )

    assert result.outcomes[0].status == roy_integrator.ROLLED_BACK
    assert result.outcomes[0].tests[0]["passed"] is False
    assert head(repo) == before and not (repo / "a.txt").exists()
    stored = roy_master.get_wave(roy_master.load_chain(state), wave.wave_id)
    assert stored.status == roy_master.FAILED
    assert stored.base_sha == before


def test_cli_rollback_returns_saved_sha(tmp_path, capsys):
    repo = make_repo(tmp_path)
    make_branch(repo, "roy/a", {"a.txt": "a\n"})
    state = tmp_path / "state"
    wave = roy_master.register_wave(state, name="волна", agents=["roy-a"])
    before = head(repo)
    roy_test_gate.integrate_with_gate(
        state,
        wave.wave_id,
        str(repo),
        "main",
        [candidate("a", "roy/a")],
        commands=[GREEN],
    )
    assert head(repo) != before

    code = roy_waves_cli.main(
        ["rollback", "--wave", wave.wave_id, "--state-dir", str(state), "--repo", str(repo)]
    )
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["rollback_sha"] == before == payload["head_sha"]
    assert head(repo) == before and not (repo / "a.txt").exists()


def test_cli_rollback_without_merge_point_is_refused(tmp_path, capsys):
    repo = make_repo(tmp_path)
    state = tmp_path / "state"
    wave = roy_master.register_wave(state, name="волна", agents=["roy-a"])

    code = roy_waves_cli.main(
        ["rollback", "--wave", wave.wave_id, "--state-dir", str(state), "--repo", str(repo)]
    )
    captured = capsys.readouterr()

    assert code == 2
    assert "точка отката не сохранена" in captured.err


def test_cli_dry_run_keeps_head_and_reports_mergeable(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("SWARMDECK_TEST_PYTHON", sys.executable)
    repo = make_repo(tmp_path)
    for area in ("unit", "integration"):
        tests = repo / "backend" / "tests" / area
        tests.mkdir(parents=True)
        (tests / "test_ok.py").write_text("def test_ok():\n    assert True\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "tests")
    make_branch(repo, "roy/a", {"a.txt": "a\n"})
    state = tmp_path / "state"
    wave = roy_master.register_wave(state, name="волна", agents=["roy-a"])
    before = head(repo)

    code = roy_test_gate.main(
        [
            "--repo",
            str(repo),
            "--state-dir",
            str(state),
            "--wave",
            wave.wave_id,
            "--branch",
            "roy/a",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["dry_run"] is True
    assert payload["mergeable"][0]["status"] == roy_integrator.DRY_RUN_MERGEABLE
    assert payload["before_sha"] == payload["after_sha"] == before == head(repo)
    assert not (repo / "a.txt").exists()
