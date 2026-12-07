"""End-to-end orchestrator scenarios: overlap, dependencies, reasons, failure,
cancellation, leases/heartbeat, cross-node resume and measured auto-scaling."""

from __future__ import annotations

import json
import threading

import pytest

from dist_testkit import FakeClock, obs, ok_runner
from sqwidix.distributed.__main__ import scenario_process_restart
from sqwidix.distributed.errors import DuplicateTaskError, LeaseError
from sqwidix.distributed.executor import ManualExecutor, ThreadedExecutor
from sqwidix.distributed.leases import LeasePolicy
from sqwidix.distributed.model import ExecutionResult, RejectReason, TaskContext, TaskSpec, TaskState
from sqwidix.distributed.orchestrator import DistributedOrchestrator
from sqwidix.distributed.registry import NodeRegistry
from sqwidix.distributed.scaling import AutoScaleConfig
from sqwidix.distributed.store import SqliteStore


class SimulatedCrash(RuntimeError):
    pass


def build(tmp_path, clock, executor, *, node_id="node-a", roles=frozenset({"coder", "lead"}),
          max_agents=4, ram_free_mb=4096, mb_per_agent=256, headroom=64, budget_usd=None,
          ttl_s=10, heartbeat_s=2, store=None, node_executors=None):
    store = store or SqliteStore(tmp_path / f"{node_id}.sqlite")
    registry = NodeRegistry(ttl_s=15)
    orch = DistributedOrchestrator(
        store=store, registry=registry, node_id=node_id,
        worktree_root=tmp_path / f"wt-{node_id}", executor=executor, clock=clock,
        lease_policy=LeasePolicy(ttl_s=ttl_s, heartbeat_s=heartbeat_s),
        autoscale_config=AutoScaleConfig(mb_per_agent=mb_per_agent, ram_headroom_mb=headroom,
                                         max_agents_per_node=max_agents),
        budget_usd=budget_usd, node_executors=node_executors,
    )
    orch.heartbeat(obs(node_id, now=clock(), roles=roles, max_agents=max_agents, ram_free_mb=ram_free_mb))
    return orch


def spec(task_id, **kwargs):
    values = {"role": "coder", "ram_mb": 256, "created_at": 1000.0}
    values.update(kwargs)
    return TaskSpec(task_id=task_id, **values)


# ---- gate: overlap within two slots and measured RAM --------------------------

def test_two_tasks_overlap_in_two_slots_and_third_is_rejected_with_reason(tmp_path):
    clock = FakeClock()
    barrier = threading.Barrier(2, timeout=10)
    hold = threading.Event()
    seen = {"overlap": False}

    def runner(ctx: TaskContext) -> ExecutionResult:
        barrier.wait(timeout=10)
        seen["overlap"] = True
        hold.wait(timeout=10)
        return ExecutionResult(True, "ok")

    executor = ThreadedExecutor(runner)
    orch = build(tmp_path, clock, executor, max_agents=2, ram_free_mb=4096, mb_per_agent=256, headroom=64)
    try:
        for task_id in ("t1", "t2", "t3"):
            orch.submit(spec(task_id, ram_mb=1024))
        first = orch.tick()
        reasons = {item.task_id: item.reason for item in first.rejections}
        assert {p.task_id for p in first.placed} == {"t1", "t2"}
        assert reasons["t3"] == RejectReason.AGENTS_CAP
        assert "2/2" in {r.task_id: r.detail for r in first.rejections}["t3"]
        hold.set()
        for _ in range(30):
            if orch.get("t1").terminal and orch.get("t2").terminal:
                break
            executor.wait(timeout=10)
            orch.tick()
        assert seen["overlap"] is True
        assert orch.get("t1").state == TaskState.DONE and orch.get("t2").state == TaskState.DONE
    finally:
        hold.set()
        executor.drain(timeout=2)
        orch.cancel("t3")
        orch.store.close()


def test_ram_admission_stops_the_third_task_even_with_free_slots(tmp_path):
    clock = FakeClock()
    executor = ManualExecutor(ok_runner)
    orch = build(tmp_path, clock, executor, max_agents=8, ram_free_mb=3000, mb_per_agent=256, headroom=64)
    for task_id in ("a", "b", "c"):
        orch.submit(spec(task_id, ram_mb=1000))
    report = orch.tick()
    assert {p.task_id for p in report.placed} == {"a", "b"}
    reasons = {item.task_id: item.reason for item in report.rejections}
    assert reasons["c"] == RejectReason.INSUFFICIENT_RAM
    orch.store.close()


# ---- gate: dependent waits ----------------------------------------------------

def test_dependent_task_waits_then_runs_after_dependency_done(tmp_path):
    clock = FakeClock()
    orch = build(tmp_path, clock, ManualExecutor(ok_runner))
    orch.submit(spec("a"))
    orch.submit(spec("b", depends_on=("a",)))
    first = orch.tick()
    assert {p.task_id for p in first.placed} == {"a"}
    assert {r.task_id: r.reason for r in first.rejections}["b"] == RejectReason.DEPENDENCY_PENDING
    result = orch.run_until_idle(max_ticks=20)
    assert not result.stalled
    assert orch.get("a").state == TaskState.DONE and orch.get("b").state == TaskState.DONE
    orch.store.close()


# ---- gate: rejection always carries a reason ---------------------------------

def test_rejection_reason_role_and_stale(tmp_path):
    clock = FakeClock()
    orch = build(tmp_path, clock, ManualExecutor(ok_runner), roles=frozenset({"coder"}))
    orch.submit(spec("browser-task", role="browser"))
    report = orch.tick()
    assert {r.task_id: r.reason for r in report.rejections}["browser-task"] == RejectReason.ROLE_MISMATCH
    orch.store.close()


def test_stalled_scheduler_reports_remaining_and_does_not_loop_forever(tmp_path):
    clock = FakeClock()
    orch = build(tmp_path, clock, ManualExecutor(ok_runner), roles=frozenset({"coder"}))
    orch.submit(spec("browser-task", role="browser"))
    result = orch.run_until_idle(max_ticks=50)
    assert result.stalled is True
    assert [view.task_id for view in result.remaining] == ["browser-task"]
    orch.store.close()


def test_missing_node_is_reported_as_no_nodes(tmp_path):
    clock = FakeClock()
    store = SqliteStore(tmp_path / "empty.sqlite")
    orch = DistributedOrchestrator(
        store=store, registry=NodeRegistry(ttl_s=15), node_id="node-a",
        worktree_root=tmp_path / "wt", executor=ManualExecutor(ok_runner), clock=clock,
        autoscale_config=AutoScaleConfig(mb_per_agent=256, ram_headroom_mb=64),
    )
    orch.submit(spec("t"))
    report = orch.tick()
    assert {r.task_id: r.reason for r in report.rejections}["t"] == RejectReason.NO_NODES
    store.close()


# ---- gate: a failed child does not stall the scheduler -----------------------

def test_child_failure_blocks_dependent_but_does_not_stall(tmp_path):
    clock = FakeClock()

    def runner(ctx: TaskContext) -> ExecutionResult:
        return ExecutionResult(False, "boom") if ctx.task.task_id == "c1" else ExecutionResult(True, "ok")

    orch = build(tmp_path, clock, ManualExecutor(runner), max_agents=6, ram_free_mb=8192)
    orch.submit(spec("p", role="lead"))
    orch.submit(spec("c1", parent_id="p"))
    orch.submit(spec("c2", parent_id="p"))
    orch.submit(spec("d", depends_on=("c1",)))
    result = orch.run_until_idle(max_ticks=30)
    assert not result.stalled
    states = {tid: orch.get(tid).state for tid in ("p", "c1", "c2", "d")}
    assert states == {"p": TaskState.DONE, "c1": TaskState.FAILED,
                      "c2": TaskState.DONE, "d": TaskState.BLOCKED}
    assert orch.get("d").reason == RejectReason.DEPENDENCY_FAILED.value
    orch.store.close()


# ---- gate: cancelling a parent cleans children -------------------------------

def test_cancel_parent_cancels_children_and_releases_every_lease(tmp_path):
    clock = FakeClock()
    orch = build(tmp_path, clock, ManualExecutor(ok_runner), max_agents=4)
    orch.submit(spec("p", role="lead"))
    orch.submit(spec("c1", parent_id="p"))
    orch.submit(spec("c2", parent_id="p"))
    orch.tick()
    assert len(orch.store.active_leases()) == 3
    assert orch.pool.busy_total() == 3
    cancelled = sorted(orch.cancel("p"))
    assert cancelled == ["c1", "c2", "p"]
    assert all(orch.get(tid).state == TaskState.CANCELLED for tid in ("p", "c1", "c2"))
    assert orch.store.active_leases() == []
    assert orch.pool.busy_total() == 0
    orch.store.close()


def test_completion_after_cancel_is_fenced(tmp_path):
    clock = FakeClock()
    release = threading.Event()

    def runner(ctx: TaskContext) -> ExecutionResult:
        release.wait(timeout=10)
        return ExecutionResult(True, "late")

    executor = ThreadedExecutor(runner)
    orch = build(tmp_path, clock, executor, max_agents=2)
    try:
        orch.submit(spec("t"))
        orch.tick()
        orch.cancel("t")
        release.set()
        executor.wait(timeout=10)
        orch.tick()  # late completion must not resurrect a cancelled task
        assert orch.get("t").state == TaskState.CANCELLED
    finally:
        release.set()
        executor.drain(timeout=2)
        orch.store.close()


# ---- leases + heartbeat + restart-safe ---------------------------------------

def test_live_task_lease_is_renewed_by_ticks(tmp_path):
    clock = FakeClock()
    release = threading.Event()

    def runner(ctx: TaskContext) -> ExecutionResult:
        release.wait(timeout=10)
        return ExecutionResult(True, "ok")

    executor = ThreadedExecutor(runner)
    orch = build(tmp_path, clock, executor, max_agents=2, ttl_s=10, heartbeat_s=2)
    try:
        orch.submit(spec("t"))
        orch.tick()
        clock.advance(8)
        orch.tick()
        clock.advance(8)  # 16 > original 10, but two renewals keep it alive
        orch.tick()
        assert orch.get("t").state == TaskState.RUNNING
        assert orch.leases.active("t") is not None
    finally:
        release.set()
        executor.drain(timeout=2)
        orch.cancel("t")
        orch.store.close()


def test_expired_lease_returns_task_to_pending(tmp_path):
    clock = FakeClock()
    store = SqliteStore(tmp_path / "s.sqlite")
    first = build(tmp_path, clock, ManualExecutor(ok_runner), node_id="node-a", max_agents=2,
                  ram_free_mb=4096, ttl_s=10, heartbeat_s=2, store=store)
    first.submit(spec("t"))
    first.tick()
    assert first.get("t").state == TaskState.RUNNING
    clock.advance(60)
    second = build(tmp_path, clock, ManualExecutor(ok_runner), node_id="node-b", max_agents=2,
                   ram_free_mb=4096, ttl_s=10, heartbeat_s=2, store=store)
    report = second.tick()
    assert report.recovered == ["t"]
    assert second.get("t").state in {TaskState.RUNNING, TaskState.PENDING}
    store.close()


def test_attempts_exhausted_terminates_with_reason(tmp_path):
    clock = FakeClock()

    def crash(ctx: TaskContext) -> ExecutionResult:
        raise SimulatedCrash("dead")

    store = SqliteStore(tmp_path / "s.sqlite")
    executor = ManualExecutor(crash)
    orch = build(tmp_path, clock, executor, max_agents=2, ttl_s=5, heartbeat_s=1, store=store)
    orch.submit(spec("t", max_attempts=1))
    orch.tick()
    executor.run_pending()
    orch.tick()
    clock.advance(30)
    report = orch.tick()
    assert "t" in report.recovered
    assert orch.get("t").state == TaskState.FAILED
    assert orch.get("t").reason == "attempts_exhausted"
    store.close()


# ---- gate: restart resumes from SQLite+worktree, no duplicate ----------------

def test_restart_on_another_node_resumes_without_duplicate_effects(tmp_path):
    path = tmp_path / "restart.sqlite"
    clock = FakeClock()
    effects: list[int] = []
    crash_once = {"done": False}

    def runner(ctx: TaskContext) -> ExecutionResult:
        for step in range(ctx.checkpoint, 3):
            assert ctx.claim_effect(f"step-{step}") is True
            effects.append(step)
            ctx.save_checkpoint(step + 1, {"step": step})
            if step == 0 and not crash_once["done"]:
                crash_once["done"] = True
                raise SimulatedCrash("node-a dies")
        ctx.write_file("result.txt", "complete")
        return ExecutionResult(True, "resumed")

    store = SqliteStore(path)
    node_a = build(tmp_path, clock, ManualExecutor(runner), node_id="node-a", max_agents=2,
                   ram_free_mb=4096, ttl_s=10, heartbeat_s=2, store=store)
    node_a.submit(spec("job", ram_mb=512))
    node_a.tick()
    node_a.executor.run_pending()
    node_a.tick()
    assert store.checkpoint_step("job") == 1
    assert node_a.get("job").state == TaskState.RUNNING
    store.close()  # process death

    clock.advance(60)
    reopened = SqliteStore(path)
    node_b = build(tmp_path, clock, ManualExecutor(runner), node_id="node-b", max_agents=2,
                   ram_free_mb=4096, ttl_s=10, heartbeat_s=2, store=reopened)
    first = node_b.tick()
    assert first.recovered == ["job"]
    node_b.executor.run_pending()
    node_b.tick()
    assert node_b.get("job").state == TaskState.DONE
    assert effects == [0, 1, 2]
    assert reopened.task_ids() == ["job"]
    assert len(reopened.effects("job")) == 3
    assert (tmp_path / "wt-node-b" / "job" / "result.txt").read_text(encoding="utf-8") == "complete"
    reopened.close()


def test_resubmit_after_restart_is_idempotent_and_conflict_refused(tmp_path):
    clock = FakeClock()
    store = SqliteStore(tmp_path / "idem.sqlite")
    orch = build(tmp_path, clock, ManualExecutor(ok_runner), store=store)
    orch.submit(spec("t"))
    assert orch.submit(spec("t")).spec == spec("t")
    with pytest.raises(DuplicateTaskError):
        orch.submit(spec("t", ram_mb=999))
    assert store.task_ids() == ["t"]
    store.close()


def test_stale_checkpoint_write_keeps_sqlite_and_worktree_cache_in_sync(tmp_path):
    clock = FakeClock()

    def runner(ctx: TaskContext) -> ExecutionResult:
        ctx.save_checkpoint(3, {"writer": "current-epoch"})
        ctx.save_checkpoint(1, {"writer": "stale-epoch"})
        return ExecutionResult(True, "ok")

    orch = build(tmp_path, clock, ManualExecutor(runner))
    orch.submit(spec("t"))
    orch.tick()
    orch.executor.run_pending()
    orch.tick()
    assert orch.store.checkpoint_step("t") == 3
    assert orch.get("t").resume_from == 3
    cached = json.loads((tmp_path / "wt-node-a" / "t" / "checkpoint.json").read_text(encoding="utf-8"))
    assert cached == {"step": 3, "payload": {"writer": "current-epoch"}}
    orch.store.close()


# ---- gate: auto-scaling is measured ------------------------------------------

def test_autoscaling_grows_with_demand_and_reaps_when_idle(tmp_path):
    clock = FakeClock()
    orch = build(tmp_path, clock, ManualExecutor(ok_runner), max_agents=8, ram_free_mb=2048,
                 mb_per_agent=512, headroom=0)
    for i in range(5):
        orch.submit(spec(f"s{i}", ram_mb=64))
    up = orch.tick()
    assert up.scaling is not None
    assert up.scaling.desired_total == 4  # memory bound: 2048 // 512
    assert up.scaling.spawned_total == 4
    assert up.scaling.node("node-a").memory_slots == 4
    for i in range(5):
        orch.cancel(f"s{i}")
    down = orch.tick()
    assert down.scaling.desired_total == 0
    assert down.scaling.reaped_total == 4
    orch.store.close()


def test_budget_limits_admission_with_reason(tmp_path):
    clock = FakeClock()
    orch = build(tmp_path, clock, ManualExecutor(ok_runner), budget_usd=1.0)
    orch.submit(spec("t", est_usd=5.0))
    report = orch.tick()
    assert {r.task_id: r.reason for r in report.rejections}["t"] == RejectReason.BUDGET_EXHAUSTED
    orch.store.close()


def test_is_cancelled_reflects_durable_state(tmp_path):
    clock = FakeClock()
    orch = build(tmp_path, clock, ManualExecutor(ok_runner))
    orch.submit(spec("t"))
    assert orch.is_cancelled("t") is False
    orch.cancel("t")
    assert orch.is_cancelled("t") is True
    orch.store.close()


def test_snapshot_reports_counts_and_pool(tmp_path):
    clock = FakeClock()
    orch = build(tmp_path, clock, ManualExecutor(ok_runner), max_agents=2)
    orch.submit(spec("t"))
    orch.tick()
    snap = orch.snapshot()
    assert snap["node_id"] == "node-a"
    assert snap["tasks"]["running"] == 1
    assert snap["pool"]["node-a"]["busy"] == 1
    assert snap["leases"] == 1
    orch.store.close()


def test_scaling_spills_to_another_eligible_node(tmp_path):
    clock = FakeClock()
    remote = ManualExecutor(ok_runner)
    orch = build(tmp_path, clock, ManualExecutor(ok_runner), max_agents=1, node_executors={"node-b": remote})
    try:
        orch.heartbeat(obs("node-b", now=clock(), max_agents=1, load1=1.0))
        orch.submit(spec("a"))
        orch.submit(spec("b"))
        report = orch.tick()
        assert {p.node_id for p in report.placed} == {"node-a", "node-b"}
        assert report.scaling.spawned_total == 2
        assert remote.pending()[0].context.node_id == "node-b"
        assert orch.run_until_idle().terminal
    finally:
        orch.store.close()


def test_estimated_budget_is_reserved_across_ticks(tmp_path):
    clock = FakeClock()
    orch = build(tmp_path, clock, ManualExecutor(ok_runner), budget_usd=1.0)
    try:
        orch.submit(spec("a", est_usd=0.75))
        orch.submit(spec("b", est_usd=0.75))
        assert [p.task_id for p in orch.tick().placed] == ["a"]
        assert orch.tick().rejected_reasons == {"b": "budget_exhausted"}
        orch.executor.run_pending()
        assert [p.task_id for p in orch.tick().placed] == ["b"]
    finally:
        orch.store.close()


def test_previous_epoch_cannot_write_after_node_takeover(tmp_path):
    clock = FakeClock()
    db = tmp_path / "shared.sqlite"
    a = build(tmp_path, clock, ManualExecutor(ok_runner), store=SqliteStore(db))
    b = None
    try:
        a.submit(spec("job"))
        a.tick()
        stale = a.executor.pending()[0].context
        stale.save_checkpoint(1, {"node": "a"})
        clock.advance(11)
        b = build(tmp_path, clock, ManualExecutor(ok_runner), node_id="node-b", store=SqliteStore(db))
        assert b.tick().recovered == ["job"]
        current = b.executor.pending()[0].context
        assert current.checkpoint == 1
        current.save_checkpoint(2, {"node": "b"})
        for action in (
            lambda: stale.save_checkpoint(9),
            lambda: stale.write_file("result.txt", "stale"),
            lambda: stale.claim_effect("next"),
            lambda: stale.add_usd(2),
        ):
            with pytest.raises(LeaseError, match="lease:fenced"):
                action()
        assert b.store.read_checkpoint("job") == {"step": 2, "payload": {"node": "b"}}
        assert current.claim_effect("next")
        assert b.store.task_usd("job") == 0
        assert stale.cancelled()
    finally:
        a.store.close()
        if b is not None:
            b.store.close()


def test_process_restart_gate_recovers_from_unclean_exit(tmp_path):
    result = scenario_process_restart(tmp_path)
    assert result["ok"], result


def test_registered_node_without_executor_is_not_dispatched_locally(tmp_path):
    clock = FakeClock()
    orch = build(tmp_path, clock, ManualExecutor(ok_runner), roles=frozenset({"lead"}))
    try:
        orch.heartbeat(obs("unwired", now=clock(), roles=frozenset({"coder"})))
        orch.submit(spec("job"))
        report = orch.tick()
        assert report.placed == []
        assert report.rejected_reasons == {"job": "role_mismatch"}
        assert report.notes == ["no executor for node(s): unwired"]
        assert orch.executor.pending() == []
    finally:
        orch.store.close()
