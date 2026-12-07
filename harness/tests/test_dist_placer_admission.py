"""Admission from measured facts and placement with role/zone/dependency/age fairness."""

from __future__ import annotations

import pytest

from dist_testkit import obs
from sqwidix.distributed.admission import AdmissionConfig, AdmissionController
from sqwidix.distributed.model import RejectReason, TaskSpec, TaskState, TaskView
from sqwidix.distributed.placer import Placer, age_fair_score, dependency_state


def spec(task_id: str = "t1", **kwargs) -> TaskSpec:
    values = {"role": "coder", "ram_mb": 1024, "created_at": 100.0}
    values.update(kwargs)
    return TaskSpec(task_id=task_id, **values)


def view(task_id: str = "t1", state: TaskState = TaskState.PENDING, attempts: int = 0, **kwargs) -> TaskView:
    return TaskView(spec=spec(task_id, **kwargs), state=state, attempts=attempts)


# ---- admission ---------------------------------------------------------------

def test_admission_grants_when_measured_free_ram_and_slots_allow():
    controller = AdmissionController(AdmissionConfig(ram_headroom_mb=128))
    decision = controller.evaluate(
        spec(ram_mb=1024), obs(now=100.0, ram_free_mb=4096),
        reserved_ram_mb=512, reserved_slots=1, slot_cap=4,
    )
    assert decision.granted is True


def test_admission_subtracts_reserved_ram_and_headroom():
    controller = AdmissionController(AdmissionConfig(ram_headroom_mb=256))
    # measured 2048 - reserved 1024 = 1024; task 1024 would leave 0 < 256 headroom
    decision = controller.evaluate(
        spec(ram_mb=1024), obs(now=100.0, ram_free_mb=2048),
        reserved_ram_mb=1024, reserved_slots=0, slot_cap=4,
    )
    assert decision.granted is False
    assert decision.reason == RejectReason.INSUFFICIENT_RAM
    assert "headroom 256" in decision.detail


def test_admission_refuses_role_and_zone_mismatch_with_reasons():
    controller = AdmissionController()
    role = controller.evaluate(
        spec(role="browser"), obs(now=100.0, roles=frozenset({"coder"})),
        reserved_ram_mb=0, reserved_slots=0, slot_cap=4,
    )
    assert role.reason == RejectReason.ROLE_MISMATCH
    zone = controller.evaluate(
        spec(zone="zone-b"), obs(now=100.0, zone="zone-a"),
        reserved_ram_mb=0, reserved_slots=0, slot_cap=4,
    )
    assert zone.reason == RejectReason.ZONE_MISMATCH


def test_admission_caps_agents_from_the_auto_scaler():
    controller = AdmissionController()
    decision = controller.evaluate(
        spec(), obs(now=100.0), reserved_ram_mb=0, reserved_slots=2, slot_cap=2,
    )
    assert decision.reason == RejectReason.AGENTS_CAP
    assert "2/2" in decision.detail


def test_admission_refuses_high_projected_load():
    controller = AdmissionController(AdmissionConfig(max_load_ratio=1.0))
    decision = controller.evaluate(
        spec(cpu_millicores=2000), obs(now=100.0, load1=3.9, cpu_count=4),
        reserved_ram_mb=0, reserved_slots=0, slot_cap=4,
    )
    assert decision.reason == RejectReason.LOAD_HIGH


def test_admission_refuses_insufficient_budget():
    controller = AdmissionController()
    decision = controller.evaluate(
        spec(est_usd=2.0), obs(now=100.0), reserved_ram_mb=0, reserved_slots=0, slot_cap=4,
        budget_remaining_usd=1.0,
    )
    assert decision.reason == RejectReason.BUDGET_EXHAUSTED


def test_admission_does_not_trust_invalid_observation():
    controller = AdmissionController()
    decision = controller.evaluate(spec(), object(), reserved_ram_mb=0, reserved_slots=0, slot_cap=4)  # type: ignore[arg-type]
    assert decision.granted is False


# ---- dependency + age fairness ----------------------------------------------

def test_dependency_state_ready_pending_failed():
    a = view("a", state=TaskState.DONE)
    b = view("b", state=TaskState.RUNNING)
    c = view("c", state=TaskState.FAILED)
    assert dependency_state(spec("x", depends_on=("a",)), {"a": a}) == "ready"
    assert dependency_state(spec("x", depends_on=("b",)), {"b": b}) == "pending"
    assert dependency_state(spec("x", depends_on=("c",)), {"c": c}) == "failed"
    missing = dependency_state(spec("x", depends_on=("nope",)), {})
    assert missing == "pending"


def test_age_fair_score_overtakes_newer_high_priority_after_window():
    old_low = spec("old", priority=0, created_at=0.0)
    new_high = spec("new", priority=500, created_at=100.0)
    assert age_fair_score(old_low, now=100.0, aging_window_s=60, age_boost=1000) == 1000
    assert age_fair_score(new_high, now=100.0, aging_window_s=60, age_boost=1000) == 500


def test_placer_age_fair_wins_with_one_slot():
    old_low = view("old", priority=0, created_at=0.0)
    new_high = view("new", priority=500, created_at=90.0)
    placer = Placer(aging_window_s=60, age_boost=1000)
    plan = placer.plan(
        [old_low, new_high], {"node": obs(now=100.0)},
        now=100.0, reserved_ram={}, reserved_slots={}, slot_caps={"node": 1},
    )
    assert [p.task_id for p in plan.placements] == ["old"]
    assert plan.by_task()["new"].reason == RejectReason.AGENTS_CAP


def test_placer_places_two_tasks_until_measured_ram_is_exhausted():
    placer = Placer()
    tasks = [view(f"t{i}", ram_mb=1000, created_at=float(i)) for i in range(3)]
    # measured 3000, headroom 256: two 1000 MB tasks fit (3000-1000-1000=1000>=256+1000? yes),
    # the third leaves 0 MB, below task+headroom.
    plan = placer.plan(
        tasks, {"node": obs(now=100.0, ram_free_mb=3000)},
        now=100.0, reserved_ram={}, reserved_slots={}, slot_caps={"node": 8},
    )
    placed = [p.task_id for p in plan.placements]
    assert placed == ["t0", "t1"]
    rejection = plan.by_task()["t2"]
    assert rejection.reason == RejectReason.INSUFFICIENT_RAM


def test_placer_dependent_waits_until_dependency_terminal():
    done = view("a", state=TaskState.DONE)
    waiting = view("b", depends_on=("a",))
    placer = Placer()
    plan = placer.plan([done, waiting], {"node": obs(now=100.0)}, now=100.0,
                       reserved_ram={}, reserved_slots={}, slot_caps={"node": 4})
    assert [p.task_id for p in plan.placements] == ["b"]


def test_placer_reports_dependency_pending_and_failed():
    pending_dep = view("a", state=TaskState.RUNNING)
    b = view("b", depends_on=("a",))
    failed_dep = view("c", state=TaskState.FAILED)
    d = view("d", depends_on=("c",))
    placer = Placer()
    plan = placer.plan([pending_dep, b, failed_dep, d], {"node": obs(now=100.0)},
                       now=100.0, reserved_ram={}, reserved_slots={}, slot_caps={"node": 4})
    assert plan.by_task()["b"].reason == RejectReason.DEPENDENCY_PENDING
    assert plan.by_task()["d"].reason == RejectReason.DEPENDENCY_FAILED


def test_placer_prefers_matching_zone_then_lower_load():
    task = view("t", zone="zone-b")
    a = obs("a", now=100.0, zone="zone-a", load1=0.0)
    b = obs("b", now=100.0, zone="zone-b", load1=2.0)
    # zone match outranks the lower-load non-matching node
    plan = Placer().plan([task], {"a": a, "b": b}, now=100.0,
                         reserved_ram={}, reserved_slots={}, slot_caps={"a": 4, "b": 4})
    assert plan.placements[0].node_id == "b"


def test_placer_reports_no_nodes_and_stale_nodes():
    task = view("t")
    no_nodes = Placer().plan([task], {}, now=100.0, stale_nodes=frozenset())
    assert no_nodes.by_task()["t"].reason == RejectReason.NO_NODES
    stale = Placer().plan([task], {}, now=100.0, stale_nodes=frozenset({"dead"}))
    assert stale.by_task()["t"].reason == RejectReason.STALE_NODE


def test_placer_reports_role_mismatch_when_no_node_has_the_role():
    task = view("t", role="browser")
    plan = Placer().plan([task], {"n": obs(now=100.0, roles=frozenset({"coder"}))}, now=100.0,
                         reserved_ram={}, reserved_slots={}, slot_caps={"n": 4})
    assert plan.by_task()["t"].reason == RejectReason.ROLE_MISMATCH


def test_placer_reports_budget_exhausted():
    task = view("t", est_usd=2.0)
    plan = Placer().plan([task], {"n": obs(now=100.0)}, now=100.0,
                         reserved_ram={}, reserved_slots={}, slot_caps={"n": 4},
                         budget_remaining_usd=0.5)
    assert plan.by_task()["t"].reason == RejectReason.BUDGET_EXHAUSTED


def test_placer_attempts_exhausted_is_not_replanned():
    task = view("t", max_attempts=3, attempts=3)
    plan = Placer().plan([task], {"n": obs(now=100.0)}, now=100.0,
                         reserved_ram={}, reserved_slots={}, slot_caps={"n": 4})
    assert plan.placements == ()
    assert plan.by_task()["t"].reason == RejectReason.ATTEMPTS_EXHAUSTED


def test_placer_is_deterministic_by_node_id_on_ties():
    task = view("t")
    nodes = {node: obs(node, now=100.0, load1=0.0) for node in ("b", "a")}
    plan = Placer().plan([task], nodes, now=100.0,
                         reserved_ram={}, reserved_slots={}, slot_caps={"a": 4, "b": 4})
    assert plan.placements[0].node_id == "a"


def test_placer_rejects_bad_aging_window():
    with pytest.raises(ValueError):
        Placer(aging_window_s=0)