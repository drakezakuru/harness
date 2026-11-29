"""Auto-scaling: agents-per-node from measured memory/budget, dynamic spawn/reap."""

from __future__ import annotations

import pytest

from dist_testkit import obs
from harness.distributed.errors import PoolError
from harness.distributed.scaling import AutoScaleConfig, AutoScaler, WorkerPool


def scaler(**kwargs) -> AutoScaler:
    values = {"mb_per_agent": 512, "ram_headroom_mb": 0, "max_agents_per_node": 8}
    values.update(kwargs)
    return AutoScaler(AutoScaleConfig(**values))


def test_desired_is_bounded_by_measured_memory():
    desired = scaler().desired(obs(now=100.0, ram_free_mb=2048), demand=5)
    assert desired.memory_slots == 4  # 2048 / 512
    assert desired.target == 4


def test_desired_is_bounded_by_demand():
    desired = scaler().desired(obs(now=100.0, ram_free_mb=8192), demand=2)
    assert desired.target == 2


def test_desired_respects_headroom_and_reservations():
    desired = scaler(ram_headroom_mb=512).desired(obs(now=100.0, ram_free_mb=2048), demand=8, reserved_ram_mb=512)
    assert desired.memory_slots == 2  # (2048 - 512 - 512) / 512


def test_desired_is_bounded_by_budget():
    desired = scaler(usd_per_agent=1.0).desired(obs(now=100.0, ram_free_mb=8192), demand=8, budget_remaining_usd=3.0)
    assert desired.budget_slots == 3
    assert desired.target == 3


def test_desired_never_below_zero_when_budget_is_spent():
    desired = scaler(usd_per_agent=1.0).desired(obs(now=100.0, ram_free_mb=8192), demand=8, budget_remaining_usd=0.0)
    assert desired.target == 0


def test_desired_respects_node_budget_when_no_global_budget():
    observed = obs(now=100.0, ram_free_mb=8192, budget_usd_remaining=2.0)
    desired = scaler(usd_per_agent=1.0).desired(observed, demand=8)
    assert desired.budget_slots == 2
    assert desired.target == 2


def test_desired_uses_the_stricter_of_node_and_global_budget():
    observed = obs(now=100.0, ram_free_mb=8192, budget_usd_remaining=2.0)
    desired = scaler(usd_per_agent=1.0).desired(observed, demand=8, budget_remaining_usd=5.0)
    assert desired.budget_slots == 2
    assert desired.target == 2


def test_desired_respects_node_max_agents():
    desired = scaler(max_agents_per_node=3).desired(obs(now=100.0, ram_free_mb=8192, max_agents=2), demand=8)
    assert desired.target == 2


def test_min_agents_is_a_floor_but_never_above_capacity():
    desired = scaler(min_agents_per_node=2).desired(obs(now=100.0, ram_free_mb=512), demand=0)
    assert desired.target == 1  # memory_slots == 1 -> floor is clamped to capacity


def test_pool_spawns_to_target_and_reaps_idle():
    pool = WorkerPool()
    spawned, reaped = pool.apply("n", 3, at=1.0)
    assert (spawned, reaped) == (3, 0)
    assert pool.size("n") == 3 and pool.idle("n") == 3
    spawned, reaped = pool.apply("n", 1, at=2.0)
    assert (spawned, reaped) == (0, 2)
    assert pool.size("n") == 1


def test_pool_never_reaps_a_busy_slot():
    pool = WorkerPool()
    pool.apply("n", 2, at=1.0)
    first = pool.acquire("n")
    assert first is not None and pool.busy("n") == 1
    spawned, reaped = pool.apply("n", 1, at=2.0)
    assert spawned == 0 and reaped == 0  # the only reapable slot is busy
    assert pool.size("n") == 2
    pool.release(first, at=3.0)
    assert pool.size("n") == 1  # released above target -> reaped immediately


def test_pool_acquire_returns_none_when_all_busy():
    pool = WorkerPool()
    pool.apply("n", 1, at=1.0)
    assert pool.acquire("n") is not None
    assert pool.acquire("n") is None


def test_pool_apply_nodes_reports_measured_scaling():
    pool = WorkerPool()
    observations = {"n": obs("n", now=100.0, ram_free_mb=2048)}
    report = pool.apply_nodes(
        scaler(), observations, {"n": 5},
        reserved_ram={}, budget_remaining_usd=None, at=100.0,
    )
    assert report.desired_total == 4
    assert report.spawned_total == 4
    node = report.node("n")
    assert node is not None and node.memory_slots == 4 and node.demand == 5
    events = [event for event in report.events if event.kind == "spawn"]
    assert len(events) == 4 and events[0].desired == 4


def test_pool_reaps_when_demand_falls_to_zero():
    pool = WorkerPool()
    observations = {"n": obs("n", now=100.0, ram_free_mb=2048)}
    pool.apply_nodes(scaler(), observations, {"n": 5}, reserved_ram={}, budget_remaining_usd=None, at=100.0)
    report = pool.apply_nodes(scaler(), observations, {"n": 0}, reserved_ram={}, budget_remaining_usd=None, at=101.0)
    assert report.desired_total == 0
    assert report.reaped_total == 4


def test_pool_apply_nodes_handles_two_nodes_independently():
    pool = WorkerPool()
    observations = {
        "a": obs("a", now=100.0, ram_free_mb=1024),
        "b": obs("b", now=100.0, ram_free_mb=2048),
    }
    report = pool.apply_nodes(scaler(), observations, {"a": 8, "b": 8}, reserved_ram={},
                              budget_remaining_usd=None, at=100.0)
    assert report.node("a").desired == 2
    assert report.node("b").desired == 4
    assert report.desired_total == 6


def test_pool_release_unknown_worker_is_false():
    pool = WorkerPool()
    assert pool.release("missing") is False


def test_pool_rejects_negative_target():
    with pytest.raises(PoolError):
        WorkerPool().apply("n", -1, at=1.0)


def test_busy_total_and_snapshot():
    pool = WorkerPool()
    pool.apply("a", 2, at=1.0)
    pool.apply("b", 1, at=1.0)
    pool.acquire("a")
    assert pool.busy_total() == 1
    snap = pool.snapshot()
    assert snap["a"] == {"size": 2, "busy": 1, "idle": 1, "desired": 2}
    assert snap["b"]["desired"] == 1