"""Real-path acceptance gate: ``python -m harness.distributed gate``.

Runs on the standard library only, against real SQLite files, real threads and a
real worktree on disk. It is the concrete scenario the task requires (not just
unit tests): two tasks overlap within two slots and measured RAM, a dependent
waits, a rejection names its reason, a child failure does not stall the scheduler,
cancelling a parent cleans its children, and a restart resumes from SQLite +
worktree without duplicating work. Auto-scaling is measured, not asserted.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path

from harness.distributed.errors import DistError
from harness.distributed.executor import ManualExecutor, ThreadedExecutor
from harness.distributed.leases import LeasePolicy
from harness.distributed.model import (
    ExecutionResult,
    NodeObservation,
    RejectReason,
    TaskState,
    TaskContext,
    TaskSpec,
)
from harness.distributed.orchestrator import DistributedOrchestrator
from harness.distributed.process import ProcessExecutor
from harness.distributed.registry import NodeRegistry, measure_linux_node
from harness.distributed.scaling import AutoScaleConfig
from harness.distributed.store import SqliteStore


class SimulatedCrash(RuntimeError):
    """A node that dies mid-task; its lease must be fenced, not trusted."""


class FakeClock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def node(
    node_id: str,
    *,
    now: float,
    ram_free_mb: int,
    max_agents: int,
    roles: frozenset[str] = frozenset({"coder", "lead"}),
    zone: str = "zone-a",
    ram_total_mb: int = 8192,
    load1: float = 0.0,
    cpu_count: int = 4,
) -> NodeObservation:
    return NodeObservation(
        node_id=node_id, observed_at=now, cpu_count=cpu_count, load1=load1,
        ram_total_mb=ram_total_mb, ram_free_mb=ram_free_mb, roles=roles, zone=zone,
        max_agents=max_agents,
    )


def _terminal(orch: DistributedOrchestrator, task_id: str) -> bool:
    view = orch.get(task_id)
    return view is not None and view.terminal


def scenario_overlap(root: Path) -> dict:
    store = SqliteStore(root / "overlap.sqlite")
    clock = FakeClock()
    barrier = threading.Barrier(2, timeout=10)
    hold = threading.Event()
    seen = {"overlap": False}

    def runner(ctx: TaskContext) -> ExecutionResult:
        barrier.wait(timeout=10)
        seen["overlap"] = True
        hold.wait(timeout=10)
        ctx.write_file("overlap.txt", ctx.task.task_id)
        return ExecutionResult(True, "done")

    registry = NodeRegistry(ttl_s=15)
    executor = ThreadedExecutor(runner)
    orch = DistributedOrchestrator(
        store=store, registry=registry, node_id="node-a", worktree_root=root / "wt-overlap",
        executor=executor, clock=clock,
        lease_policy=LeasePolicy(ttl_s=30, heartbeat_s=5),
        autoscale_config=AutoScaleConfig(mb_per_agent=256, ram_headroom_mb=64, max_agents_per_node=8),
    )
    orch.heartbeat(node("node-a", now=clock(), ram_free_mb=4096, max_agents=2))
    for task_id in ("t1", "t2", "t3"):
        orch.submit(TaskSpec(task_id=task_id, role="coder", ram_mb=1024, created_at=clock()))
    first = orch.tick()
    placed = {item.task_id for item in first.placed}
    reasons = {item.task_id: item.reason for item in first.rejections}
    # Both slots and measured RAM are held by t1/t2, so a second tick still rejects t3.
    second = orch.tick()
    reasons_second = {item.task_id: item.reason for item in second.rejections}
    hold.set()
    for _ in range(30):
        if _terminal(orch, "t1") and _terminal(orch, "t2"):
            break
        executor.wait(timeout=10)
        orch.tick()
    orch.cancel("t3")
    states = {tid: orch.get(tid).state.value for tid in ("t1", "t2", "t3")}
    ok = (
        placed == {"t1", "t2"}
        and seen["overlap"]
        and reasons.get("t3") == RejectReason.AGENTS_CAP
        and reasons_second.get("t3") == RejectReason.AGENTS_CAP
        and states["t1"] == "done" and states["t2"] == "done"
    )
    store.close()
    return {"ok": ok, "placed": sorted(placed), "overlap": seen["overlap"],
            "states": states, "t3_reason": reasons.get("t3").value if reasons.get("t3") else None,
            "t3_reason_second": reasons_second.get("t3").value if reasons_second.get("t3") else None}


def scenario_dependency(root: Path) -> dict:
    store = SqliteStore(root / "dependency.sqlite")
    clock = FakeClock()
    executor = ManualExecutor(lambda ctx: ExecutionResult(True, "done"))
    registry = NodeRegistry(ttl_s=15)
    orch = DistributedOrchestrator(
        store=store, registry=registry, node_id="node-a", worktree_root=root / "wt-dep",
        executor=executor, clock=clock,
        autoscale_config=AutoScaleConfig(mb_per_agent=256, ram_headroom_mb=64, max_agents_per_node=4),
    )
    orch.heartbeat(node("node-a", now=clock(), ram_free_mb=4096, max_agents=4))
    orch.submit(TaskSpec(task_id="a", role="coder", ram_mb=256, created_at=clock()))
    orch.submit(TaskSpec(task_id="b", role="coder", ram_mb=256, depends_on=("a",), created_at=clock()))
    first = orch.tick()
    first_placed = {item.task_id for item in first.placed}
    first_reason = {item.task_id: item.reason for item in first.rejections}.get("b")
    result = orch.run_until_idle(max_ticks=20)
    states = {tid: orch.get(tid).state.value for tid in ("a", "b")}
    ok = (first_placed == {"a"} and first_reason == RejectReason.DEPENDENCY_PENDING
          and states["a"] == "done" and states["b"] == "done" and not result.stalled)
    store.close()
    return {"ok": ok, "first_placed": sorted(first_placed), "b_first_reason":
            first_reason.value if first_reason else None, "states": states, "stalled": result.stalled}


def scenario_rejected_reason(root: Path) -> dict:
    store = SqliteStore(root / "rejected.sqlite")
    clock = FakeClock()
    executor = ManualExecutor(lambda ctx: ExecutionResult(True, "done"))
    registry = NodeRegistry(ttl_s=15)
    orch = DistributedOrchestrator(
        store=store, registry=registry, node_id="node-a", worktree_root=root / "wt-rej",
        executor=executor, clock=clock,
        autoscale_config=AutoScaleConfig(mb_per_agent=256, ram_headroom_mb=64, max_agents_per_node=4),
    )
    orch.heartbeat(node("node-a", now=clock(), ram_free_mb=4096, max_agents=4, roles=frozenset({"coder"})))
    orch.submit(TaskSpec(task_id="need-browser", role="browser", ram_mb=256, created_at=clock()))
    report = orch.tick()
    reason = {item.task_id: item.reason for item in report.rejections}.get("need-browser")
    ok = reason == RejectReason.ROLE_MISMATCH
    store.close()
    return {"ok": ok, "reason": reason.value if reason else None}


def scenario_child_failure(root: Path) -> dict:
    store = SqliteStore(root / "child.sqlite")
    clock = FakeClock()

    def runner(ctx: TaskContext) -> ExecutionResult:
        if ctx.task.task_id == "c1":
            return ExecutionResult(False, "child boom")
        return ExecutionResult(True, "ok")

    executor = ManualExecutor(runner)
    registry = NodeRegistry(ttl_s=15)
    orch = DistributedOrchestrator(
        store=store, registry=registry, node_id="node-a", worktree_root=root / "wt-child",
        executor=executor, clock=clock,
        autoscale_config=AutoScaleConfig(mb_per_agent=256, ram_headroom_mb=64, max_agents_per_node=6),
    )
    orch.heartbeat(node("node-a", now=clock(), ram_free_mb=8192, max_agents=6))
    orch.submit(TaskSpec(task_id="p", role="lead", ram_mb=256, created_at=clock()))
    orch.submit(TaskSpec(task_id="c1", role="coder", ram_mb=256, parent_id="p", created_at=clock()))
    orch.submit(TaskSpec(task_id="c2", role="coder", ram_mb=256, parent_id="p", created_at=clock()))
    orch.submit(TaskSpec(task_id="d", role="coder", ram_mb=256, depends_on=("c1",), created_at=clock()))
    result = orch.run_until_idle(max_ticks=30)
    states = {tid: orch.get(tid).state.value for tid in ("p", "c1", "c2", "d")}
    d_reason = orch.get("d").reason
    ok = (not result.stalled and states == {"p": "done", "c1": "failed", "c2": "done", "d": "blocked"}
          and d_reason == RejectReason.DEPENDENCY_FAILED.value)
    store.close()
    return {"ok": ok, "states": states, "d_reason": d_reason, "stalled": result.stalled}


def scenario_cancel_children(root: Path) -> dict:
    store = SqliteStore(root / "cancel.sqlite")
    clock = FakeClock()
    executor = ManualExecutor(lambda ctx: ExecutionResult(True, "done"))
    registry = NodeRegistry(ttl_s=15)
    orch = DistributedOrchestrator(
        store=store, registry=registry, node_id="node-a", worktree_root=root / "wt-cancel",
        executor=executor, clock=clock,
        autoscale_config=AutoScaleConfig(mb_per_agent=256, ram_headroom_mb=64, max_agents_per_node=4),
    )
    orch.heartbeat(node("node-a", now=clock(), ram_free_mb=4096, max_agents=4))
    orch.submit(TaskSpec(task_id="p", role="lead", ram_mb=256, created_at=clock()))
    orch.submit(TaskSpec(task_id="c1", role="coder", ram_mb=256, parent_id="p", created_at=clock()))
    orch.submit(TaskSpec(task_id="c2", role="coder", ram_mb=256, parent_id="p", created_at=clock()))
    orch.tick()
    running_before = len(orch.store.active_leases())
    cancelled = sorted(orch.cancel("p"))
    states = {tid: orch.get(tid).state.value for tid in ("p", "c1", "c2")}
    active_after = len(orch.store.active_leases())
    ok = (running_before == 3 and cancelled == ["c1", "c2", "p"]
          and set(states.values()) == {"cancelled"} and active_after == 0)
    store.close()
    return {"ok": ok, "cancelled": cancelled, "states": states,
            "leases_before": running_before, "leases_after": active_after}


def scenario_restart_resume(root: Path) -> dict:
    path = root / "restart.sqlite"
    store = SqliteStore(path)
    clock = FakeClock()
    effects: list[int] = []
    crash_once = {"done": False}

    def runner(ctx: TaskContext) -> ExecutionResult:
        start = ctx.checkpoint
        for step in range(start, 3):
            claimed = ctx.claim_effect(f"step-{step}")
            if not claimed:
                raise AssertionError(f"duplicate effect step-{step}")
            effects.append(step)
            ctx.save_checkpoint(step + 1, {"step": step})
            if step == 0 and not crash_once["done"]:
                crash_once["done"] = True
                raise SimulatedCrash("node-a dies mid-task")
        ctx.write_file("result.txt", "complete")
        return ExecutionResult(True, "resumed")

    registry_a = NodeRegistry(ttl_s=15)
    executor_a = ManualExecutor(runner)
    orch_a = DistributedOrchestrator(
        store=store, registry=registry_a, node_id="node-a", worktree_root=root / "wt-a",
        executor=executor_a, clock=clock, lease_policy=LeasePolicy(ttl_s=10, heartbeat_s=2),
        autoscale_config=AutoScaleConfig(mb_per_agent=256, ram_headroom_mb=64, max_agents_per_node=2),
    )
    orch_a.heartbeat(node("node-a", now=clock(), ram_free_mb=4096, max_agents=2, roles=frozenset({"coder"})))
    orch_a.submit(TaskSpec(task_id="job", role="coder", ram_mb=512, created_at=clock()))
    orch_a.tick()
    executor_a.run_pending()
    orch_a.tick()  # collects the crash, leaves the lease to expire
    checkpoint_after_crash = store.checkpoint_step("job")
    state_after_crash = orch_a.get("job").state.value
    store.close()  # simulate process death; reopen on a different node

    clock.advance(60)
    store_b = SqliteStore(path)
    registry_b = NodeRegistry(ttl_s=15)
    executor_b = ManualExecutor(runner)
    orch_b = DistributedOrchestrator(
        store=store_b, registry=registry_b, node_id="node-b", worktree_root=root / "wt-b",
        executor=executor_b, clock=clock, lease_policy=LeasePolicy(ttl_s=10, heartbeat_s=2),
        autoscale_config=AutoScaleConfig(mb_per_agent=256, ram_headroom_mb=64, max_agents_per_node=2),
    )
    orch_b.heartbeat(node("node-b", now=clock(), ram_free_mb=4096, max_agents=2, roles=frozenset({"coder"})))
    first_b = orch_b.tick()
    recovered = list(first_b.recovered)
    executor_b.run_pending()
    orch_b.tick()
    final = orch_b.get("job")
    worktree_file = (root / "wt-b" / "job" / "result.txt")
    result_content = worktree_file.read_text(encoding="utf-8") if worktree_file.exists() else None
    rows = store_b.task_ids()
    ok = (
        checkpoint_after_crash == 1 and state_after_crash == "running"
        and recovered == ["job"]
        and final.state == TaskState.DONE and effects == [0, 1, 2]
        and result_content == "complete" and rows == ["job"]
        and len(store_b.effects("job")) == 3
    )
    store_b.close()
    return {"ok": ok, "checkpoint_after_crash": checkpoint_after_crash,
            "recovered": recovered, "final_state": final.state.value, "effects": effects,
            "task_rows": rows, "result": result_content}


def scenario_autoscaling(root: Path) -> dict:
    store = SqliteStore(root / "scaling.sqlite")
    clock = FakeClock()
    executor = ManualExecutor(lambda ctx: ExecutionResult(True, "done"))
    registry = NodeRegistry(ttl_s=15)
    orch = DistributedOrchestrator(
        store=store, registry=registry, node_id="node-a", worktree_root=root / "wt-scale",
        executor=executor, clock=clock,
        autoscale_config=AutoScaleConfig(mb_per_agent=512, ram_headroom_mb=0, max_agents_per_node=8),
    )
    orch.heartbeat(node("node-a", now=clock(), ram_free_mb=2048, max_agents=8, roles=frozenset({"coder"})))
    for i in range(5):
        orch.submit(TaskSpec(task_id=f"s{i}", role="coder", ram_mb=64, created_at=clock()))
    up = orch.tick()
    up_desired = up.scaling.desired_total if up.scaling else None
    up_spawned = up.scaling.spawned_total if up.scaling else None
    for i in range(5):
        orch.cancel(f"s{i}")
    down = orch.tick()
    down_desired = down.scaling.desired_total if down.scaling else None
    down_reaped = down.scaling.reaped_total if down.scaling else None
    ok = up_desired == 4 and up_spawned == 4 and down_desired == 0 and down_reaped == 4
    store.close()
    return {"ok": ok, "up_desired": up_desired, "up_spawned": up_spawned,
            "down_desired": down_desired, "down_reaped": down_reaped,
            "memory_slots": up.scaling.nodes[0].memory_slots if up.scaling else None}


def scenario_process_scaling(root: Path) -> dict:
    observation = measure_linux_node("process-node", roles=frozenset({"coder"}),
                                     zone="zone-a", max_agents=2)
    store = SqliteStore(root / "process-scale.sqlite")
    # A deterministic, network-free job; its readiness file proves that the
    # interpreter actually entered the job, not just that Popen returned.
    job = [sys.executable, "-c", "from pathlib import Path; import time; "
           "Path('ready').touch(); time.sleep(30)"]
    try:
        with ProcessExecutor({"coder": job}) as executor:
            orch = DistributedOrchestrator(
                store=store, registry=NodeRegistry(), node_id=observation.node_id,
                worktree_root=root / "process-scale", executor=executor, budget_usd=1.0,
                autoscale_config=AutoScaleConfig(mb_per_agent=128, usd_per_agent=0.5),
            )
            orch.heartbeat(replace(observation, budget_usd_remaining=0.5))
            for tid in ("parent", "kid"):
                orch.submit(TaskSpec(tid, "coder", 128, cpu_millicores=10,
                                     parent_id="parent" if tid == "kid" else None,
                                     priority=1 if tid == "parent" else 0))
            limited = orch.tick()
            orch.heartbeat(replace(observation, observed_at=time.time(), budget_usd_remaining=1.0))
            up = orch.tick()
            ready = [root / "process-scale" / tid / "ready" for tid in ("parent", "kid")]
            deadline = time.monotonic() + 5
            while not all(path.is_file() for path in ready) and time.monotonic() < deadline:
                time.sleep(0.01)
            overlap = all(path.is_file() for path in ready) and executor.metrics()["active"] == 2
            cancelled = orch.cancel("parent")
            down = orch.tick()
            metrics = executor.metrics()
            ok = (limited.scaling.desired_total == 1 and up.scaling.desired_total == 2
                  and overlap and sorted(cancelled) == ["kid", "parent"]
                  and down.scaling.desired_total == 0 and not store.active_leases()
                  and metrics == {"spawned": 2, "reaped": 2, "active": 0, "peak": 2})
            return {"ok": ok, "overlap": overlap, "cancelled": cancelled,
                    "budget_limited": limited.scaling.desired_total,
                    "up": up.scaling.desired_total, "down": down.scaling.desired_total,
                    "ram_available_mb": observation.ram_free_mb, "cpu_count": observation.cpu_count,
                    "load1": observation.load1, **metrics}
    finally:
        store.close()


def _git_fixture(root: Path) -> str:
    """Build an isolated Git object without committing to any live branch."""
    repo = root / "git-source"
    subprocess.run(["git", "init", "-q", str(repo)], check=True, timeout=10)
    git = ["git", "-C", str(repo)]
    (repo / "base.txt").write_text("pinned base", encoding="utf-8")
    subprocess.run([*git, "add", "base.txt"], check=True, timeout=10)
    tree = subprocess.check_output([*git, "write-tree"], text=True, timeout=10).strip()
    return subprocess.check_output(
        [*git, "-c", "user.name=Gate", "-c", "user.email=gate@example.invalid",
         "commit-tree", tree, "-m", "isolated gate fixture"], text=True, timeout=10,
    ).strip()


def _process_restart_stage(root: Path, stage: str, commit: str) -> None:
    first = stage == "first"
    node_id = "node-a" if first else "node-b"
    clock = FakeClock(1000.0 if first else 1060.0)
    store = SqliteStore(root / "process-restart.sqlite")

    def runner(ctx: TaskContext) -> ExecutionResult:
        if not (ctx.worktree_path / ".git").is_file() or (ctx.worktree_path / "base.txt").read_text() != "pinned base":
            raise AssertionError("pinned Git worktree missing")
        if first:
            if not ctx.claim_effect("first"):
                raise AssertionError("initial marker already exists")
            ctx.write_file("handoff.txt", "from node-a")
            ctx.save_checkpoint(1)
            os._exit(17)  # no cleanup or closing of the SQLite connection
        if ctx.checkpoint != 1 or (ctx.worktree_path / "handoff.txt").read_text() != "from node-a":
            return ExecutionResult(False, "handoff missing")
        if ctx.claim_effect("first") or not ctx.claim_effect("second"):
            return ExecutionResult(False, "unexpected duplicate marker")
        ctx.write_file("result.txt", "complete")
        return ExecutionResult(True)

    executor = ManualExecutor(runner)
    orch = DistributedOrchestrator(
        store=store, registry=NodeRegistry(), node_id=node_id,
        worktree_root=root / node_id, executor=executor, clock=clock,
        git_repository=root / "git-source",
    )
    try:
        orch.heartbeat(node(node_id, now=clock(), ram_free_mb=2048, max_agents=1))
        if first:
            orch.submit(TaskSpec(task_id="handoff", role="coder", ram_mb=256,
                                 created_at=clock(), git_commit=commit))
        report = orch.tick()
        if not first and report.recovered != ["handoff"]:
            raise AssertionError("expired lease not recovered")
        executor.run_pending()
        orch.tick()
        if orch.get("handoff").state != TaskState.DONE:
            raise AssertionError("handoff did not complete")
    finally:
        store.close()


def scenario_process_restart(root: Path) -> dict:
    code = (
        "import sys; from pathlib import Path; "
        "from harness.distributed.__main__ import _process_restart_stage; "
        "_process_restart_stage(Path(sys.argv[1]), sys.argv[2], sys.argv[3])"
    )
    command = [sys.executable, "-c", code, str(root)]
    commit = _git_fixture(root)
    first = subprocess.run([*command, "first", commit], timeout=20, check=False)
    second = subprocess.run([*command, "second", commit], timeout=20, check=False)
    store = SqliteStore(root / "process-restart.sqlite")
    try:
        view = store.get_task("handoff")
        markers = store.effects("handoff")
        rows = store.task_ids()
        results = list((root / "node-b" / "handoff").glob("epoch-2-*/result.txt"))
        ok = (first.returncode == 17 and second.returncode == 0 and view is not None
              and view.state == TaskState.DONE and view.lease_epoch == 2
              and markers == ["first", "second"] and rows == ["handoff"]
              and len(results) == 1 and results[0].read_text() == "complete")
        return {"ok": ok, "process_exit_codes": [first.returncode, second.returncode],
                "epoch": view.lease_epoch if view else None, "markers": markers, "rows": rows,
                "git_commit": commit}
    finally:
        store.close()


SCENARIOS = (
    ("overlap_2_slots_ram", scenario_overlap),
    ("dependent_waits", scenario_dependency),
    ("rejected_reason", scenario_rejected_reason),
    ("child_failure_no_stall", scenario_child_failure),
    ("cancel_parent_children", scenario_cancel_children),
    ("restart_no_duplicate", scenario_restart_resume),
    ("autoscaling_measured", scenario_autoscaling),
    ("process_restart", scenario_process_restart),
    ("process_autoscaling_cancel", scenario_process_scaling),
)


def run_gate(*, keep: bool = False) -> int:
    root = Path(tempfile.mkdtemp(prefix="harness-dist-gate-"))
    results = []
    try:
        for name, scenario in SCENARIOS:
            try:
                outcome = scenario(root)
            except Exception as exc:  # noqa: BLE001 - the gate reports, it does not crash
                outcome = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            results.append({"scenario": name, **outcome})
        passed = sum(1 for item in results if item.get("ok"))
        print(f"dist-orch gate: {passed}/{len(results)} scenarios passed")
        for item in results:
            marker = "PASS" if item.get("ok") else "FAIL"
            detail = {key: value for key, value in item.items() if key not in ("scenario", "ok")}
            print(f"  [{marker}] {item['scenario']}: {json.dumps(detail, ensure_ascii=False, sort_keys=True)}")
        if keep:
            print(f"artifacts: {root}")
        return 0 if passed == len(results) else 1
    finally:
        if not keep:
            shutil.rmtree(root, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m harness.distributed")
    sub = parser.add_subparsers(dest="cmd")
    gate = sub.add_parser("gate", help="run the real-path acceptance gate")
    gate.add_argument("--keep", action="store_true", help="keep the temporary SQLite/worktree directory")
    parser.add_argument("--keep", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.cmd in (None, "gate"):
        return run_gate(keep=getattr(args, "keep", False))
    parser.error("unknown command")
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except DistError as exc:  # pragma: no cover - defensive top-level
        print(f"dist-orch: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(2)
