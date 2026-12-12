"""F-01: merge-план зоны — changed_files, владение, argv без shell и откат."""

from __future__ import annotations

from pathlib import Path

import pytest

from sqwidix import zone_merge as zm
from sqwidix import zone_plan as zp

FIXTURES = Path(__file__).with_name("fixtures")
BASE = "a" * 40
ZONE_SHA = "b" * 40
PRE = "c" * 40
POST = "d" * 40


def _zone(zone_id: str = "z-s140-01") -> zp.Zone:
    items = zp.parse_plan_items((FIXTURES / "zone-plan-worklike.md").read_text(encoding="utf-8"))
    plan = zp.build_zone_plan(items, zp.load_zone_map(FIXTURES / "zone-map.toml"))
    return plan.zone(zone_id)


def _merge_plan(**overrides: object) -> zm.MergePlan:
    params: dict[str, object] = {
        "worktree": "/tmp/zr-demo/integration",
        "integration_branch": "zones/zr-demo/integration",
        "base_sha": BASE,
        "zone_sha": ZONE_SHA,
        "pre_merge_sha": PRE,
        "changed_files": ["harness/src/harness/planner_route.py"],
    }
    params.update(overrides)
    return zm.plan_merge(_zone(), **params)  # type: ignore[arg-type]


def test_parse_changed_files_normalizes_and_deduplicates() -> None:
    output = "harness/src/a.py\n\n./harness/src/b.py\n harness/src/a.py \n"
    assert zm.parse_changed_files(output) == ("harness/src/a.py", "harness/src/b.py")
    assert zm.changed_files(output) == ("harness/src/a.py", "harness/src/b.py")
    with pytest.raises(zm.ZoneMergeError) as error:
        zm.parse_changed_files("../escape.py")
    assert error.value.code == "invalid_changed_path"


def test_plan_merge_commands_are_argv_without_shell() -> None:
    plan = _merge_plan()
    assert plan.shell is False
    commands = plan.commands
    for argv in (commands.diff, commands.head, commands.merge, commands.abort, commands.reset):
        assert isinstance(argv, tuple)
        assert argv[0] == "git"
        assert all(isinstance(part, str) for part in argv)
        assert all("\n" not in part and "\x00" not in part for part in argv)
    assert commands.merge == (
        "git",
        "-C",
        "/tmp/zr-demo/integration",
        "merge",
        "--no-ff",
        "--no-edit",
        "zones/zr-demo/z-s140-01",
    )
    assert commands.diff[-1] == f"{BASE}..{ZONE_SHA}"
    assert plan.pre_merge_sha == PRE
    assert plan.zone_sha == ZONE_SHA
    assert "--no-verify" not in commands.merge
    joined = " ".join(plan.to_dict()["commands"]["merge"])
    assert ";" not in joined and "&&" not in joined and "|" not in joined


def test_ownership_violation_rejects_foreign_file() -> None:
    with pytest.raises(zm.ZoneMergeError) as error:
        _merge_plan(changed_files=["harness/src/harness/planner_route.py", "harness/src/harness/other.py"])
    assert error.value.code == "ownership_violation"
    assert "harness/src/harness/other.py" in error.value.details["files"]
    assert error.value.details["reasons"] == ("not_owned",)


def test_already_merged_file_is_ownership_violation() -> None:
    with pytest.raises(zm.ZoneMergeError) as error:
        _merge_plan(already_merged=["harness/src/harness/planner_route.py"])
    assert error.value.code == "ownership_violation"
    assert error.value.details["reasons"] == ("already_merged",)


def test_directory_ownership_covers_nested_file() -> None:
    zone = _zone()
    directory_zone = zp.Zone(
        id=zone.id,
        title=zone.title,
        items=zone.items,
        files=("harness/src/harness",),
        depends=zone.depends,
        checks=zone.checks,
        acceptance=zone.acceptance,
        role=zone.role,
        wave=zone.wave,
    )
    plan = zm.plan_merge(
        directory_zone,
        worktree="/tmp/zr-demo/integration",
        integration_branch="zones/zr-demo/integration",
        base_sha=BASE,
        zone_sha=ZONE_SHA,
        pre_merge_sha=PRE,
        changed_files=["harness/src/harness/planner_route.py"],
    )
    assert plan.changed_files == ("harness/src/harness/planner_route.py",)


def test_rollback_plan_uses_abort_or_reset_and_never_push() -> None:
    plan = _merge_plan()
    conflict = zm.rollback_plan(plan, "merge_conflict")
    assert [step.name for step in conflict.steps] == ["abort"]
    assert conflict.steps[0].argv == plan.commands.abort
    failed = zm.rollback_plan(plan, "check_failed")
    assert [step.name for step in failed.steps] == ["reset"]
    assert failed.steps[0].argv == plan.commands.reset
    assert failed.steps[0].argv[-1] == PRE
    acceptance = zm.rollback_plan(plan, "acceptance_open")
    assert [step.name for step in acceptance.steps] == ["reset"]
    ownership = zm.rollback_plan(plan, "ownership_violation")
    assert ownership.empty
    for rollback in (conflict, failed, acceptance, ownership):
        for step in rollback.steps:
            assert step.argv[0] == "git"
            assert "push" not in step.argv


def test_evaluate_merge_records_pre_and_post_sha() -> None:
    plan = _merge_plan()
    outcome = zm.evaluate_merge(
        plan, post_merge_sha=POST, checks=[zm.CheckOutcome("pytest_planner", "pass")]
    )
    assert outcome.status == "merged"
    assert outcome.pre_merge_sha == PRE
    assert outcome.merge_sha == POST
    assert outcome.reason is None
    assert outcome.rollback is None
    assert outcome.to_dict()["changed_files"] == ["harness/src/harness/planner_route.py"]


def test_evaluate_merge_rejects_failed_check_and_plans_reset() -> None:
    plan = _merge_plan()
    outcome = zm.evaluate_merge(
        plan,
        post_merge_sha=POST,
        checks=[zm.CheckOutcome("pytest_planner", "pass"), zm.CheckOutcome("guards", "fail")],
    )
    assert outcome.status == "rejected"
    assert outcome.reason == "check_failed"
    assert outcome.merge_sha == POST
    assert outcome.rollback is not None
    assert [step.name for step in outcome.rollback.steps] == ["reset"]
    assert outcome.rollback.pre_merge_sha == PRE


def test_evaluate_merge_same_sha_is_merge_failure() -> None:
    plan = _merge_plan()
    outcome = zm.evaluate_merge(plan, post_merge_sha=PRE, checks=[])
    assert outcome.status == "rejected"
    assert outcome.reason == "merge_failed"


def test_invalid_sha_and_ref_are_rejected() -> None:
    with pytest.raises(zm.ZoneMergeError) as error:
        _merge_plan(base_sha="not-a-sha")
    assert error.value.code == "invalid_sha"
    with pytest.raises(zm.ZoneMergeError) as error:
        zm.merge_argv("/tmp/wt", "--upload-pack=evil")
    assert error.value.code == "invalid_ref"
    with pytest.raises(zm.ZoneMergeError) as error:
        zm.plan_merge(
            _zone(),
            worktree="/tmp/wt",
            integration_branch="main",
            base_sha=BASE,
            zone_sha=ZONE_SHA,
            pre_merge_sha=PRE,
            changed_files=[],
        )
    assert error.value.code == "invalid_ref"


def test_ownership_conflicts_reports_reason() -> None:
    conflicts = zm.ownership_conflicts(
        ["harness/src/a.py", "harness/src/b.py"],
        owned=["harness/src/a.py", "harness/src/b.py"],
        already_merged=["harness/src/b.py"],
    )
    assert [(item.path, item.reason) for item in conflicts] == [
        ("harness/src/b.py", "already_merged"),
    ]
    assert conflicts[0].to_dict() == {
        "path": "harness/src/b.py",
        "reason": "already_merged",
    }
