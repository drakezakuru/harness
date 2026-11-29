"""Волна 5: integrator — порядок, зоны, конфликты, secret scan и откат по красным тестам."""

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_qa_scratch import (
    local_scratch,  # noqa: F401 — explicit fixture shared by direct Git tests
)

from swarmdeck.services import roy_integrator as integrator
from swarmdeck.services import roy_master, roy_rollback, roy_test_gate
from swarmdeck.wire.errors import SwarmError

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


def candidate(job_id, branch, *, zone="", files=(), priority=0, tests_passed=None, age=0):
    return integrator.BranchCandidate(
        job_id=job_id,
        branch=branch,
        zone=zone,
        files=files,
        priority=priority,
        submitted_at=datetime(2026, 10, 19, tzinfo=UTC) + timedelta(minutes=age),
        tests_passed=tests_passed,
    )


def test_order_priority_then_fifo():
    items = [candidate("b", "roy/b", priority=1, age=2), candidate("a", "roy/a", priority=5, age=3)]
    assert [item.job_id for item in integrator.order_candidates(items)] == ["a", "b"]


def test_plan_merge_defers_zone_and_files():
    accepted, deferred = integrator.plan_merge(
        [
            candidate("a", "roy/a", zone="swarmdeck", files=("backend/x.py",)),
            candidate("b", "roy/b", zone="swarmdeck", files=("backend/y.py",)),
            candidate("c", "roy/c", zone="site", files=("backend/x.py",)),
        ]
    )
    assert [item.job_id for item in accepted] == ["a"]
    reasons = {item.job_id: reason for item, reason, _files in deferred}
    assert reasons == {"b": integrator.DEFERRED_ZONE, "c": integrator.DEFERRED_FILES}


def test_integrate_two_branches_green(tmp_path):
    repo = make_repo(tmp_path)
    make_branch(repo, "roy/a", {"a.txt": "a\n"})
    make_branch(repo, "roy/b", {"b.txt": "b\n"})
    result = integrator.integrate_branches(
        str(repo), "main", [candidate("a", "roy/a"), candidate("b", "roy/b")], [GREEN]
    )
    assert result.all_ok and len(result.merged) == 2
    assert (repo / "a.txt").exists() and (repo / "b.txt").exists()


def test_conflict_rolls_back_second_branch(tmp_path):
    repo = make_repo(tmp_path)
    make_branch(repo, "roy/a", {"same.txt": "a\n"})
    make_branch(repo, "roy/b", {"same.txt": "b\n"})
    before = head(repo)
    result = integrator.integrate_branches(
        str(repo), "main", [candidate("a", "roy/a", age=0), candidate("b", "roy/b", age=1)], [GREEN]
    )
    statuses = {outcome.job_id: outcome.status for outcome in result.outcomes}
    assert statuses["a"] == integrator.MERGED
    assert statuses["b"] == integrator.CONFLICT
    assert (repo / "same.txt").read_text() == "a\n"
    assert head(repo) != before


def test_red_tests_roll_back_merge(tmp_path):
    repo = make_repo(tmp_path)
    make_branch(repo, "roy/a", {"a.txt": "a\n"})
    before = head(repo)
    result = integrator.integrate_branches(str(repo), "main", [candidate("a", "roy/a")], [RED])
    outcome = result.outcomes[0]
    assert outcome.status == integrator.ROLLED_BACK and outcome.tests[0]["passed"] is False
    assert head(repo) == before and not (repo / "a.txt").exists()


def test_secret_scan_blocks_branch(tmp_path):
    repo = make_repo(tmp_path)
    secret = "sk-" + "z" * 30
    make_branch(repo, "roy/a", {"a.txt": secret + "\n"})
    before = head(repo)
    result = integrator.integrate_branches(str(repo), "main", [candidate("a", "roy/a")], [GREEN])
    outcome = result.outcomes[0]
    assert outcome.status == integrator.BLOCKED_SECRET and "llm_key" in outcome.secret_kinds
    assert head(repo) == before


def test_dirty_working_tree_refused(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "base.txt").write_text("dirty\n")
    with pytest.raises(SwarmError):
        integrator.integrate_branches(str(repo), "main", [], [GREEN])


def test_bad_target_branch_refused(tmp_path):
    repo = make_repo(tmp_path)
    for branch in ("--all", "bad..branch", "bad branch", ""):
        with pytest.raises(SwarmError):
            integrator.integrate_branches(str(repo), branch, [], [GREEN])


def test_untracked_owner_files_refused(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "owner-work.txt").write_text("не трогать\n")
    with pytest.raises(SwarmError):
        integrator.integrate_branches(str(repo), "main", [], [GREEN])


def test_tests_passed_false_is_skipped(tmp_path):
    repo = make_repo(tmp_path)
    make_branch(repo, "roy/a", {"a.txt": "a\n"})
    result = integrator.integrate_branches(
        str(repo), "main", [candidate("a", "roy/a", tests_passed=False)], [GREEN]
    )
    assert result.outcomes[0].status == integrator.SKIPPED_TESTS
    assert not (repo / "a.txt").exists()

# ---- защищённые пути (a14-paths) -------------------------------------------------------------------------------


def test_protected_paths_classifies_env_etc_dontdo_migrations_and_secrets():
    files = [
        ".env",
        ".env.local",
        "app.py",
        "/etc/passwd",
        "etc/hosts",
        "dontdo/ЗАПРЕТЫ.md",
        "backend/alembic/versions/9999_x.py",
        "backend/migrations/0001.sql",
        "secrets/token.txt",
        "deploy/cert.pem",
        "id_rsa",
    ]
    assert integrator.protected_paths(files) == tuple(sorted(path for path in files if path != "app.py"))
    assert integrator.protected_reason("backend/swarmdeck/services/jobs.py") is None


@pytest.mark.parametrize(
    "protected_path",
    [".env", "dontdo/notes.md", "backend/alembic/versions/9999_x.py", "secrets/key.txt"],
)
def test_merge_into_protected_path_is_forbidden(tmp_path, protected_path):
    repo = make_repo(tmp_path)
    make_branch(repo, "roy/a", {protected_path: "x\n"})
    before = head(repo)
    result = integrator.integrate_branches(str(repo), "main", [candidate("a", "roy/a")], [GREEN])
    outcome = result.outcomes[0]
    assert outcome.status == integrator.FORBIDDEN
    assert protected_path in outcome.protected_paths
    assert head(repo) == before and not (repo / protected_path).exists()


def test_protected_path_can_be_merged_only_with_explicit_confirmation(tmp_path):
    repo = make_repo(tmp_path)
    make_branch(repo, "roy/a", {".env": "SAFE=1\n"})
    result = integrator.integrate_branches(
        str(repo), "main", [candidate("a", "roy/a")], [GREEN], confirm_protected_paths=(".env",)
    )
    assert result.outcomes[0].status == integrator.MERGED
    assert (repo / ".env").read_text() == "SAFE=1\n"


def test_confirmation_of_one_protected_path_does_not_unlock_another(tmp_path):
    repo = make_repo(tmp_path)
    make_branch(repo, "roy/a", {".env.local": "X=1\n"})
    before = head(repo)
    result = integrator.integrate_branches(
        str(repo), "main", [candidate("a", "roy/a")], [GREEN], confirm_protected_paths=(".env",)
    )
    outcome = result.outcomes[0]
    assert outcome.status == integrator.FORBIDDEN
    assert outcome.protected_paths == (".env.local",)
    assert head(repo) == before


def test_dry_run_reports_mergeable_without_moving_head(tmp_path):
    repo = make_repo(tmp_path)
    make_branch(repo, "roy/a", {"a.txt": "a\n"})
    make_branch(repo, "roy/b", {"b.txt": "b\n"})
    before = head(repo)
    result = integrator.integrate_branches(
        str(repo), "main", [candidate("a", "roy/a"), candidate("b", "roy/b")], [GREEN], dry_run=True
    )
    statuses = {outcome.job_id: outcome.status for outcome in result.outcomes}
    assert statuses == {
        "a": integrator.DRY_RUN_MERGEABLE,
        "b": integrator.DRY_RUN_MERGEABLE,
    }
    assert all(outcome.tests[0]["passed"] for outcome in result.outcomes)
    assert result.dry_run and result.before_sha == before and result.after_sha == before
    assert head(repo) == before
    assert not (repo / "a.txt").exists() and not (repo / "b.txt").exists()


def test_dry_run_reports_conflict_without_moving_head(tmp_path):
    repo = make_repo(tmp_path)
    make_branch(repo, "roy/a", {"same.txt": "a\n"})
    make_branch(repo, "roy/b", {"same.txt": "b\n"})
    before = head(repo)
    result = integrator.integrate_branches(
        str(repo), "main", [candidate("a", "roy/a"), candidate("b", "roy/b")], [GREEN], dry_run=True
    )
    statuses = {outcome.job_id: outcome.status for outcome in result.outcomes}
    assert statuses["a"] == integrator.DRY_RUN_MERGEABLE
    assert statuses["b"] == integrator.CONFLICT
    assert result.after_sha == before == head(repo)
    assert not (repo / "same.txt").exists()


def test_dry_run_red_tests_do_not_touch_head(tmp_path):
    repo = make_repo(tmp_path)
    make_branch(repo, "roy/a", {"a.txt": "a\n"})
    before = head(repo)
    result = integrator.integrate_branches(
        str(repo), "main", [candidate("a", "roy/a")], [RED], dry_run=True
    )
    assert result.outcomes[0].status == integrator.DRY_RUN_TESTS_FAILED
    assert result.outcomes[0].tests[0]["passed"] is False
    assert result.after_sha == before == head(repo)
    assert not (repo / "a.txt").exists()


def test_empty_gate_blocks_merge(tmp_path):
    repo = make_repo(tmp_path)
    make_branch(repo, "roy/a", {"a.txt": "a\n"})
    before = head(repo)
    result = integrator.integrate_branches(str(repo), "main", [candidate("a", "roy/a")], [])
    assert result.outcomes[0].status == integrator.SKIPPED_TESTS
    assert head(repo) == before and not (repo / "a.txt").exists()


def test_gate_red_marks_wave_failed_and_saves_sha(tmp_path):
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
    assert result.outcomes[0].status == integrator.ROLLED_BACK
    stored = roy_master.get_wave(roy_master.load_chain(state), wave.wave_id)
    assert stored.status == roy_master.FAILED
    assert stored.base_sha == before == stored.head_sha
    assert head(repo) == before


def test_rollback_returns_saved_sha(tmp_path):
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
    assert head(repo) != before and (repo / "a.txt").exists()

    result = roy_rollback.rollback_wave(state, wave.wave_id, repo=repo)
    assert result.rollback_sha == before and result.head_sha == before
    assert head(repo) == before and not (repo / "a.txt").exists()
    stored = roy_master.get_wave(roy_master.load_chain(state), wave.wave_id)
    assert stored.status == roy_master.FAILED and stored.rolled_back_at is not None


def test_rollback_refuses_stale_or_unknown_point(tmp_path):
    repo = make_repo(tmp_path)
    state = tmp_path / "state"
    wave = roy_master.register_wave(state, name="волна", agents=["roy-a"])
    with pytest.raises(SwarmError) as missing:
        roy_rollback.rollback_wave(state, wave.wave_id, repo=repo)
    assert missing.value.code.value == "state_conflict"


def test_wave_gate_requires_unit_and_integration():
    commands = roy_test_gate.gate_commands(sys.executable)
    assert [command.argv[-2:] for command in commands] == [
        ("backend/tests/unit", "-q"),
        ("backend/tests/integration", "-q"),
    ]
    assert roy_test_gate.gate_env()["PYTHONPATH"] == "{repo}/backend:{repo}"


def test_dry_run_keeps_scratch_receipts_but_removes_only_own_tree(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    make_branch(repo, "roy/a", {"a.txt": "a\n"})
    exclude = repo / ".git" / "info" / "exclude"
    exclude.write_text("# owner ignores\nowner-cache/\n")
    config_before = (repo / ".git" / "config").read_bytes()
    retained = integrator.swarm_scratch.allocate(repo, operation="previous-run")
    owner_scratch = retained.root / "owner-data"
    owner_scratch.mkdir()
    (owner_scratch / "keep.txt").write_text("keep")
    original_allocate = integrator.swarm_scratch.allocate
    allocations = []

    def allocate(*args, **kwargs):
        scratch = original_allocate(*args, **kwargs)
        allocations.append(scratch)
        return scratch

    monkeypatch.setattr(integrator.swarm_scratch, "allocate", allocate)
    result = integrator.integrate_branches(
        str(repo), "main", [candidate("a", "roy/a")], [GREEN, GREEN], dry_run=True,
    )
    assert result.all_ok and len(allocations) == 3
    copy, first, second = allocations
    assert copy.operation == "integration-copy"
    assert first.operation == second.operation == "integration-test"
    assert first.root != second.root
    assert first.root.is_relative_to(copy.root / "runs") and second.root.is_relative_to(copy.root / "runs")
    assert not Path(first.workspace).exists() and first.workspace == second.workspace
    assert list(copy.tests.iterdir()) == []
    for scratch in allocations:
        receipt = json.loads((scratch.root / ".swarm-scratch.json").read_text())
        assert receipt["root"] == str(scratch.root) and receipt["operation"] == scratch.operation
    assert (owner_scratch / "keep.txt").read_text() == "keep"
    assert (repo / ".git" / "config").read_bytes() == config_before
    assert exclude.read_text() == "# owner ignores\nowner-cache/\n/scratch/\n"
    assert git(repo, "status", "--porcelain=v1", "--untracked-files=all").stdout == ""
    assert len(git(repo, "worktree", "list", "--porcelain").stdout.split("worktree ")) == 2


def test_dry_run_allocation_failure_never_creates_implicit_temp(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    make_branch(repo, "roy/a", {"a.txt": "a\n"})
    before = head(repo)

    def unavailable(*args, **kwargs):
        raise RuntimeError("scratch unavailable")

    monkeypatch.setattr(integrator.swarm_scratch, "allocate", unavailable)
    from unittest.mock import Mock

    mkdtemp = Mock()
    monkeypatch.setattr(integrator.tempfile, "mkdtemp", mkdtemp)
    with pytest.raises(RuntimeError, match="scratch unavailable"):
        integrator.integrate_branches(str(repo), "main", [candidate("a", "roy/a")], [GREEN], dry_run=True)
    mkdtemp.assert_not_called()
    assert head(repo) == before and not (repo / "a.txt").exists()


def test_scratch_preparation_failure_rolls_back_merge(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    make_branch(repo, "roy/a", {"a.txt": "a\n"})
    before = head(repo)

    def unavailable(*args, **kwargs):
        raise RuntimeError("scratch unavailable")

    monkeypatch.setattr(integrator.swarm_scratch, "allocate", unavailable)
    result = integrator.integrate_branches(str(repo), "main", [candidate("a", "roy/a")], [GREEN])
    assert result.outcomes[0].status == integrator.ROLLED_BACK
    assert "scratch unavailable" in result.outcomes[0].tests[0]["stderr"]
    assert head(repo) == before and not (repo / "a.txt").exists()
