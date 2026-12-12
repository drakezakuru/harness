"""F-01: волновой runner зон — изоляция worktree, один base SHA, merge и отчёты.

Тесты работают на временном git-репозитории и фейковом runner'е (без модели и сети):
7 пунктов фикстуры дают 6+ зон, две волны и батчи по 3; merge идёт последовательно в
integration-worktree, падение зоны не отменяет остальные, зависимые зоны — ``skipped``.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from harness import zone_plan as zp
from harness import zone_run as zr
from harness.children import ROLES, ChildManager, ChildReport
from harness.limits import Limits

FIXTURES = Path(__file__).with_name("fixtures")
OK = (sys.executable, "-c", "raise SystemExit(0)")
FAIL = (sys.executable, "-c", "raise SystemExit(3)")
CHECKS = {
    "pytest_planner": OK,
    "pytest_merge": OK,
    "pytest_acceptance": OK,
    "check_docs": OK,
    "pytest_cli": OK,
    "pytest_store": OK,
    "pytest_wire": OK,
    "guards": OK,
}
WAVE0_BATCH1 = ("z-s140-01", "z-s140-02", "z-s140-03")


def _plan(parallel: int = 3) -> zp.ZonePlan:
    items = zp.parse_plan_items((FIXTURES / "zone-plan-worklike.md").read_text(encoding="utf-8"))
    return zp.build_zone_plan(items, zp.load_zone_map(FIXTURES / "zone-map.toml"), parallel=parallel)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)


def _git_ok(repo: Path, *args: str) -> str:
    result = _git(repo, *args)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _make_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert _git(repo, "init", "-q").returncode == 0
    assert _git(repo, "config", "user.email", "t@example.com").returncode == 0
    assert _git(repo, "config", "user.name", "T").returncode == 0
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    assert _git(repo, "add", "-A").returncode == 0
    assert _git(repo, "commit", "-qm", "base").returncode == 0
    return repo, _git_ok(repo, "rev-parse", "HEAD")


class FakeZones:
    """Фейковый runner зон: пишет первый файл владения и возвращает машинный отчёт."""

    def __init__(self, *, fail: set[str] | None = None, no_changes: set[str] | None = None,
                 barrier_ids: set[str] | None = None, blockers: list[str] | None = None) -> None:
        self.fail = fail or set()
        self.no_changes = no_changes or set()
        self.barrier_ids = barrier_ids or set()
        self.blockers = blockers or []
        self.barrier: threading.Barrier | None = None
        self.starts: list[str] = []
        self.worktrees: dict[str, str] = {}
        self.branches: dict[str, str] = {}
        self.base_shas: set[str] = set()
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def __call__(self, child_id, role, goal, depth, rights, **params):
        zone = params.get("zone")
        assert zone is not None, "spawn_zone обязан передать zone-контекст"
        with self._lock:
            self.starts.append(zone.zone_id)
            self.worktrees[zone.zone_id] = zone.worktree
            self.branches[zone.zone_id] = zone.branch
            self.base_shas.add(zone.base_sha)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            if self.barrier is not None and zone.zone_id in self.barrier_ids:
                self.barrier.wait(timeout=10)
            if zone.zone_id in self.fail:
                raise RuntimeError("zone boom")
            if zone.zone_id not in self.no_changes:
                target = Path(zone.worktree) / zone.files[0]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(f"{zone.zone_id} payload\n", encoding="utf-8")
            acceptance_ids = re.findall(r"`(S\d{3}-\d{2}/\d+)`", zone.brief)
            return ChildReport(
                child_id, role, "zone ok", False, "finish",
                report={
                    "acceptance": [{"id": item, "status": "met"} for item in acceptance_ids],
                    "blockers": list(self.blockers),
                },
            )
        finally:
            with self._lock:
                self.active -= 1


def _manager(fake: FakeZones) -> ChildManager:
    return ChildManager(fake, Limits(), depth=0, parent_rights=ROLES["lead"], owner="root")


def _run(tmp_path: Path, fake: FakeZones, *, checks=None, config=None, keep_worktrees=None,
         events: list[tuple[str, dict]] | None = None):
    config = config if config is not None else {"parallel": 3, "guard_checks": ["guards"]}
    return zr.run_zone_plan(
        _manager(fake), repo=tmp_path / "repo", plan=_plan(),
        zones_dir=tmp_path / "zones", run_id="zr-demo", config=config,
        checks=checks or CHECKS, keep_worktrees=keep_worktrees,
        observer=(lambda name, payload: events.append((name, payload))) if events is not None else None,
    )


def _show(repo: Path, branch: str, path: str) -> subprocess.CompletedProcess[str]:
    return _git(repo, "show", f"{branch}:{path}")


def test_zone_run_demo_merges_all_zones_from_one_base(tmp_path: Path) -> None:
    repo, base = _make_repo(tmp_path)
    fake = FakeZones()
    result = _run(tmp_path, fake)

    assert result.status == "completed"
    assert [zone.status for zone in result.zones] == ["merged"] * 7
    assert len(fake.starts) == 7
    assert fake.base_shas == {base}
    assert len(set(fake.worktrees.values())) == 7
    for zone_id, worktree in fake.worktrees.items():
        assert Path(worktree).parent == tmp_path / "zones" / "worktrees"
        assert fake.branches[zone_id] == f"zones/zr-demo/{zone_id}"
    assert _git_ok(repo, "rev-parse", "HEAD") == base
    assert _git(repo, "status", "--porcelain").stdout.strip() == ""
    assert _git(repo, "rev-parse", "--verify", "zones/zr-demo/integration").returncode == 0
    merged = _show(repo, "zones/zr-demo/integration", "harness/src/harness/planner_route.py")
    assert merged.returncode == 0 and "z-s140-01 payload" in merged.stdout


def test_zone_run_writes_zones_json_and_plan_run_md(tmp_path: Path) -> None:
    _make_repo(tmp_path)
    result = _run(tmp_path, FakeZones())

    assert result.zones_json == tmp_path / "zones" / "zones.json"
    assert result.plan_md == tmp_path / "zones" / "PLAN-RUN.md"
    assert (result.zones_json.stat().st_mode & 0o777) == 0o600
    assert (result.plan_md.stat().st_mode & 0o777) == 0o600
    report = json.loads(result.zones_json.read_text(encoding="utf-8"))
    assert report["schema"] == 1
    assert report["run_id"] == "zr-demo"
    assert report["base_sha"] == _git_ok(tmp_path / "repo", "rev-parse", "HEAD")
    assert report["integration_branch"] == "zones/zr-demo/integration"
    assert [[len(batch) for batch in wave["batches"]] for wave in report["waves"]] == [[3, 3], [1]]
    assert report["config"] == {"parallel": 3, "zone_steps": 60, "zone_seconds": 1800.0}
    assert report["totals"] == {"merged": 7, "failed": 0, "rejected": 0, "skipped": 0}
    assert {zone["status"] for zone in report["zones"]} == {"merged"}
    assert all(zone["commit_sha"] and zone["changed_files"] for zone in report["zones"])
    summary = result.plan_md.read_text(encoding="utf-8")
    assert "PLAN-RUN zr-demo" in summary
    assert "z-s140-01" in summary
    assert "payload" not in summary  # тела файлов в отчёт не попадают


def test_failed_zone_does_not_cancel_others_and_skips_dependents(tmp_path: Path) -> None:
    _make_repo(tmp_path)
    fake = FakeZones(fail={"z-s140-01"})
    events: list[tuple[str, dict]] = []
    result = _run(tmp_path, fake, events=events)

    assert result.status == "partial"
    statuses = {zone.zone.id: zone.status for zone in result.zones}
    assert statuses["z-s140-01"] == "failed"
    assert statuses["z-s140-07"] == "skipped"
    assert statuses["z-s140-02"] == "merged" and statuses["z-s140-03"] == "merged"
    assert result.report["totals"] == {"merged": 5, "failed": 1, "rejected": 0, "skipped": 1}
    skipped = next(zone for zone in result.zones if zone.zone.id == "z-s140-07")
    assert skipped.reason == "dependency_failed"
    assert "z-s140-07" not in fake.starts
    started = [payload["zone"] for name, payload in events if name == "plan.zone.started"]
    assert "z-s140-07" not in started
    finished = [payload for name, payload in events if name == "plan.zone.finished"]
    assert any(item["zone"] == "z-s140-01" and item["status"] == "failed" for item in finished)
    assert any(item["zone"] == "z-s140-07" and item["status"] == "skipped" for item in finished)


def test_no_changes_is_failed_not_success(tmp_path: Path) -> None:
    _make_repo(tmp_path)
    fake = FakeZones(no_changes={"z-s140-03"})
    result = _run(tmp_path, fake)
    state = next(zone for zone in result.zones if zone.zone.id == "z-s140-03")
    assert state.status == "failed"
    assert state.reason == "no_changes"
    assert state.commit_sha is None
    assert result.status == "partial"


def test_worktree_failure_is_failed_and_never_shared(tmp_path: Path) -> None:
    repo, _ = _make_repo(tmp_path)
    occupied = tmp_path / "zones" / "worktrees" / "z-s140-02"
    occupied.mkdir(parents=True)
    fake = FakeZones()
    result = _run(tmp_path, fake)

    state = next(zone for zone in result.zones if zone.zone.id == "z-s140-02")
    assert state.status == "failed"
    assert state.reason == "worktree_unavailable"
    assert "z-s140-02" not in fake.starts
    assert not (repo / "harness" / "src" / "harness" / "planner_merge.py").exists()
    assert next(zone for zone in result.zones if zone.zone.id == "z-s140-01").status == "merged"


def test_post_merge_check_failure_rolls_back_only_integration(tmp_path: Path) -> None:
    repo, base = _make_repo(tmp_path)
    checks = dict(CHECKS, pytest_cli=FAIL)
    fake = FakeZones()
    events: list[tuple[str, dict]] = []
    result = _run(tmp_path, fake, checks=checks, events=events)

    state = next(zone for zone in result.zones if zone.zone.id == "z-s140-05")
    assert state.status == "rejected"
    assert state.reason == "check_failed"
    assert result.status == "partial"
    assert _show(repo, "zones/zr-demo/integration", "harness/src/harness/planner_cli.py").returncode != 0
    assert _show(repo, "zones/zr-demo/integration", "harness/src/harness/planner_route.py").returncode == 0
    assert _git_ok(repo, "rev-parse", "HEAD") == base
    assert _git(repo, "status", "--porcelain").stdout.strip() == ""
    rejected = [payload for name, payload in events if name == "plan.zone.rejected"]
    assert any(item["zone"] == "z-s140-05" and item["reason"] == "check_failed" for item in rejected)


def test_batch_runs_zones_in_parallel_threads(tmp_path: Path) -> None:
    _make_repo(tmp_path)
    fake = FakeZones(barrier_ids=set(WAVE0_BATCH1))
    fake.barrier = threading.Barrier(3)
    result = _run(tmp_path, fake)

    assert result.status == "completed"
    assert fake.max_active >= 3
    assert fake.barrier.n_waiting == 0


def test_events_order_and_no_child_events(tmp_path: Path) -> None:
    _make_repo(tmp_path)
    events: list[tuple[str, dict]] = []
    result = _run(tmp_path, FakeZones(), events=events)
    assert result.status == "completed"
    names = [name for name, _ in events]
    assert names[0] == "plan.wave.started"
    assert names[-1] == "plan.run.finished"
    assert names.count("plan.wave.started") == 2
    assert names.count("plan.wave.finished") == 2
    assert names.count("plan.zone.started") == 7
    assert names.count("plan.zone.merged") == 7
    assert not any(name.startswith("child.") for name in names)
    first_merge = names.index("plan.zone.merge.started")
    first_merged = names.index("plan.zone.merged")
    assert first_merge < first_merged


def test_reports_are_redacted(tmp_path: Path) -> None:
    _make_repo(tmp_path)
    secret = "sk-ABCDEFGHIJKLMNOPQRST123456"
    result = _run(tmp_path, FakeZones(blockers=[secret]))
    payload = result.zones_json.read_text(encoding="utf-8")
    assert secret not in payload
    assert "секрет вырезан" in payload
    assert secret not in result.plan_md.read_text(encoding="utf-8")


def test_keep_worktrees_leaves_directories_and_paths(tmp_path: Path) -> None:
    _make_repo(tmp_path)
    config = {"parallel": 3, "guard_checks": ["guards"], "keep_worktrees": True}
    result = _run(tmp_path, FakeZones(), config=config)
    assert result.status == "completed"
    for zone in result.zones:
        assert zone.worktree is not None and Path(zone.worktree).is_dir()
    assert (tmp_path / "zones" / "worktrees" / "integration").is_dir()
    report = json.loads(result.zones_json.read_text(encoding="utf-8"))
    assert all(zone["worktree"] for zone in report["zones"])


def test_parallel_four_and_token_keys_are_rejected() -> None:
    with pytest.raises(zr.PlanSplitConfigError) as error:
        zr.parse_plan_split_config({"parallel": 4})
    assert error.value.code == "invalid_parallel"
    for key in ("tokens", "max_kb", "context_kb"):
        with pytest.raises(zr.PlanSplitConfigError) as error:
            zr.parse_plan_split_config({key: 100})
        assert error.value.code == "token_budgets_forbidden"
    with pytest.raises(zr.PlanSplitConfigError):
        zr.parse_plan_split_config({"unknown": 1})
    with pytest.raises(zr.PlanSplitConfigError):
        zr.parse_plan_split_config({"zone_steps": 0})
    with pytest.raises(zr.PlanSplitConfigError):
        zr.parse_plan_split_config({"guard_checks": [f"g{i}" for i in range(9)]})
    config = zr.parse_plan_split_config({"zone_steps": "off", "zone_seconds": "off"})
    assert config.zone_steps == "off" and config.zone_seconds == "off"


def test_config_accepts_object_and_parallel_mismatch_fails(tmp_path: Path) -> None:
    _make_repo(tmp_path)
    config = zr.parse_plan_split_config({"parallel": 3, "guard_checks": ["guards"]})
    assert config.parallel == 3
    from types import SimpleNamespace

    as_object = zr.parse_plan_split_config(SimpleNamespace(parallel=2, guard_checks=["guards"]))
    assert as_object.parallel == 2 and as_object.zone_steps == 60
    with pytest.raises(zr.ZoneRunError) as error:
        zr.run_zone_plan(
            _manager(FakeZones()), repo=tmp_path / "repo", plan=_plan(parallel=2),
            zones_dir=tmp_path / "zones", run_id="zr-demo", config=config, checks=CHECKS,
        )
    assert error.value.code == "parallel_mismatch"
