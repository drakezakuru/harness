"""0.1.4.6 I1: under an owner gate (sidecar `mode: plan`) a plan-phase `finish` is reviewed like `plan_write`.

The chat-first Desktop start asks the model for `plan_write`, but a model may answer with a plain `finish`
carrying the plan in its report. Before this the run simply ended: no `plan.ready`, the owner never saw the
plan (found by the native Electron spec against the real sidecar). Without a gate (CLI `--phase plan`,
headless) the finish still just saves the plan artifact.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from conftest import FakeModel, act, make_config, make_deps
from sqwidix.loop import PHASE_PLAN, run_task

PLAN = {"plan": "# Plan\n- step 1", "files_planned": ["a.txt"], "risks": [], "checks": ["read"]}


def _gate(decisions: list[tuple[str, str]], seen: list[dict[str, Any]]):
    queue = list(decisions)

    def gate(payload: dict[str, Any]) -> dict[str, Any]:
        seen.append(payload)
        decision, note = queue.pop(0)
        return {"decision": decision, "note": note}

    return gate


def test_finish_without_gate_still_just_saves_the_plan(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    (tmp_path / "work").mkdir()
    model = FakeModel([act("finish", summary="plan ready", report=dict(PLAN))])
    deps, _ = make_deps(model, phase=PHASE_PLAN)
    report = run_task(cfg, deps, "план", "s-plan-nogate")

    assert report.stop_reason == "finish" and report.phase == PHASE_PLAN
    assert isinstance(report.report, dict) and "approved" not in report.report
    assert Path(report.report["plan_path"]).exists()


def test_finish_under_gate_is_reviewed_and_approval_ends_the_plan_run(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    (tmp_path / "work").mkdir()
    seen: list[dict[str, Any]] = []
    model = FakeModel([act("finish", summary="plan ready", report=dict(PLAN))])
    deps, _ = make_deps(model, phase=PHASE_PLAN, plan_gate=_gate([("approve", "")], seen))
    report = run_task(cfg, deps, "план", "s-plan-approve")

    assert len(seen) == 1 and str(seen[0]["plan_id"]).startswith("pl-")
    assert "# Plan" in seen[0]["plan_content"]
    assert report.stop_reason == "finish" and report.partial is False
    assert report.report["approved"] is True
    assert Path(report.report["plan_path"]).exists()


def test_finish_under_gate_revise_keeps_the_run_going(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    (tmp_path / "work").mkdir()
    seen: list[dict[str, Any]] = []
    model = FakeModel([
        act("finish", summary="v1", report=dict(PLAN)),
        act("finish", summary="v2", report={**PLAN, "plan": "# Plan\n- step 1\n- step 2"}),
    ])
    deps, lines = make_deps(model, phase=PHASE_PLAN, plan_gate=_gate([("revise", "add step 2"), ("approve", "")], seen))
    report = run_task(cfg, deps, "план", "s-plan-revise")

    assert len(seen) == 2 and seen[0]["plan_id"] != seen[1]["plan_id"]
    plan_files = sorted((Path(cfg.session.dir) / "s-plan-revise" / "plan").glob("plan-*.md"))
    assert len(plan_files) == 2
    assert report.stop_reason == "finish" and report.partial is False
    assert report.report["approved"] is True
    assert "step 2" in report.report["plan_content"]
    assert any("add step 2" in line for line in lines)


def test_finish_under_gate_stop_ends_paused(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    (tmp_path / "work").mkdir()
    seen: list[dict[str, Any]] = []
    model = FakeModel([act("finish", summary="plan ready", report=dict(PLAN))])
    deps, _ = make_deps(model, phase=PHASE_PLAN, plan_gate=_gate([("stop", "")], seen))
    report = run_task(cfg, deps, "план", "s-plan-stop")

    assert len(seen) == 1
    assert report.stop_reason == "stopped" and report.partial is True
