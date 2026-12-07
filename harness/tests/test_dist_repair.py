from dataclasses import replace

import pytest

from sqwidix.distributed import (
    DistributedOrchestrator, ExecutionResult, LeaseError, LeasePolicy, ManualExecutor,
    NodeRegistry, Placer, PullExecutor, SqliteStore, TaskSpec, TaskState, TaskView,
    ValidationError, measure_linux_node,
)
from sqwidix.distributed.__main__ import FakeClock, _git_fixture, node, scenario_process_scaling
from sqwidix.distributed.model import MAX_PRIORITY


def test_real_processes_follow_budget_and_cancel(tmp_path, monkeypatch):
    # Keep the pytest case deterministic; the CLI gate uses uncapped host load.
    measured = measure_linux_node("process-node", roles=frozenset({"coder"}), zone="zone-a", max_agents=2)
    monkeypatch.setattr("sqwidix.distributed.__main__.measure_linux_node",
                        lambda *_a, **_kw: replace(measured, load1=0))
    result = scenario_process_scaling(tmp_path)
    assert result["ok"], result
    assert result["peak"] == result["spawned"] == result["reaped"] == 2


def test_cpu_reservation_and_aging_across_priority_range():
    obs = node("a", now=181, ram_free_mb=4096, max_agents=2, cpu_count=1)
    old = TaskView(TaskSpec("old", "coder", 128, cpu_millicores=700, priority=-MAX_PRIORITY), TaskState.PENDING)
    fresh = TaskView(TaskSpec("fresh", "coder", 128, cpu_millicores=700,
                              priority=MAX_PRIORITY, created_at=181), TaskState.PENDING)
    plan = Placer().plan([fresh, old], {"a": obs}, now=181)
    assert [p.task_id for p in plan.placements] == ["old"]
    assert plan.by_task()["fresh"].reason.value == "load_high"


def test_pull_takeover_restores_git_and_durable_completion(tmp_path):
    a, b = PullExecutor("a"), PullExecutor("b")
    clock = FakeClock()
    commit = _git_fixture(tmp_path)
    store = SqliteStore(tmp_path / "state.sqlite")
    orch = DistributedOrchestrator(
        store=store, registry=NodeRegistry(ttl_s=5), node_id="a", worktree_root=tmp_path / "coordinator",
        executor=a, node_executors={"b": b}, clock=clock, lease_policy=LeasePolicy(10, 2),
    )
    observation = node("a", now=clock(), ram_free_mb=4096, max_agents=1)
    with pytest.raises(LeaseError, match="identity_mismatch"):
        b.observe(orch, observation)
    a.observe(orch, observation)
    orch.submit(TaskSpec("job", "coder", 128, git_commit=commit))
    assert orch.tick().placed[0].node_id == "a"
    first = a.claim()
    assert a.claim() is None and first.attempt == 1
    workspace = first.materialize(tmp_path / "first", git_repository=tmp_path / "git-source")
    assert (workspace / ".git").is_file()
    with pytest.raises(ValidationError, match="git_metadata"):
        a.checkpoint(first.lease_id, first.epoch, 1, {}, {"a.txt": b"x", ".git": b"bad"})
    assert store.list_worktree_files("job") == []
    assert a.claim_effect(first.lease_id, first.epoch, "once")
    a.checkpoint(first.lease_id, first.epoch, 1, {"saved": True}, {"job.txt": b"from a"})
    clock.advance(6)
    a.heartbeat(first.lease_id, first.epoch)
    clock.advance(5)
    assert orch.tick().recovered == []  # the worker, not tick, renewed the lease
    clock.advance(6)
    b.observe(orch, replace(observation, node_id="b", observed_at=clock()))
    assert orch.tick().recovered == ["job"]
    with pytest.raises(LeaseError, match="fenced"):
        a.complete(first.lease_id, first.epoch, ExecutionResult(True))
    resumed = b.claim()
    path = resumed.materialize(tmp_path / "second", git_repository=tmp_path / "git-source")
    assert (path / "job.txt").read_bytes() == b"from a"
    assert (path / "base.txt").read_text() == "pinned base"
    assert resumed.checkpoint == {"step": 1, "payload": {"saved": True}}
    assert resumed.epoch == resumed.attempt == 2
    assert not b.claim_effect(resumed.lease_id, resumed.epoch, "once")
    b.complete(resumed.lease_id, resumed.epoch, ExecutionResult(True))
    reopened = SqliteStore(tmp_path / "state.sqlite")
    try:
        assert reopened.require_task("job").state == TaskState.DONE
        assert reopened.require_task("job").attempts == 2
    finally:
        reopened.close()
    assert orch.tick().completed == [("job", TaskState.DONE)]
    assert store.active_leases() == []
    store.close()


def test_missing_git_repository_fails_only_affected_task(tmp_path):
    clock = FakeClock()
    store = SqliteStore(tmp_path / "state.sqlite")
    orch = DistributedOrchestrator(
        store=store, registry=NodeRegistry(), node_id="a", worktree_root=tmp_path / "wt",
        executor=ManualExecutor(lambda _: ExecutionResult(True)), clock=clock,
    )
    orch.heartbeat(node("a", now=clock(), ram_free_mb=4096, max_agents=2))
    orch.submit(TaskSpec("bad", "coder", 128, git_commit="a" * 40))
    orch.submit(TaskSpec("good", "coder", 128))
    assert orch.run_until_idle().terminal
    assert orch.get("bad").reason == "worktree:git_repository_required"
    assert orch.get("good").state == TaskState.DONE
    assert store.active_leases() == []
    store.close()


def test_dispatch_sees_committed_lease(tmp_path):
    clock = FakeClock()
    store = SqliteStore(tmp_path / "state.sqlite")
    reader = SqliteStore(store.path)
    seen = []

    class Observer(ManualExecutor):
        def submit(self, ctx):
            row = reader.require_task(ctx.task.task_id)
            seen.append((row.state, row.lease_id, reader.active_leases()[0].lease_id))
            return super().submit(ctx)

    try:
        orch = DistributedOrchestrator(
            store=store, registry=NodeRegistry(), node_id="a", worktree_root=tmp_path / "wt",
            executor=Observer(lambda _: ExecutionResult(True)), clock=clock,
        )
        orch.heartbeat(node("a", now=clock(), ram_free_mb=4096, max_agents=1))
        orch.submit(TaskSpec("job", "coder", 128))
        assert orch.tick().placed[0].task_id == "job"
        assert seen == [(TaskState.RUNNING, orch.get("job").lease_id, orch.get("job").lease_id)]
    finally:
        reader.close()
        store.close()


def test_late_child_of_cancelled_ancestor_is_not_dispatched(tmp_path):
    clock = FakeClock()
    store = SqliteStore(tmp_path / "state.sqlite")
    try:
        orch = DistributedOrchestrator(
            store=store, registry=NodeRegistry(), node_id="a", worktree_root=tmp_path / "wt",
            executor=ManualExecutor(lambda _: ExecutionResult(True)), clock=clock,
        )
        orch.heartbeat(node("a", now=clock(), ram_free_mb=4096, max_agents=2))
        orch.submit(TaskSpec("parent", "coder", 128))
        orch.submit(TaskSpec("finished", "coder", 128, parent_id="parent"))
        orch.run_until_idle()
        assert orch.cancel("parent") == []  # finished ancestors still stop future descendants
        late = TaskSpec("late", "coder", 128, parent_id="finished")
        assert orch.submit(late).state == TaskState.CANCELLED
        assert orch.submit(late).state == TaskState.CANCELLED
        assert not orch.tick().placed
        assert not store.active_leases()
    finally:
        store.close()
