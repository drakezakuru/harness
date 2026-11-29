"""Durable store and fenced leases: idempotency, checkpoints, effects, expiry, heartbeat."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from dist_testkit import FakeClock
from harness.distributed.errors import DuplicateTaskError, LeaseError, StoreError
from harness.distributed.leases import LeaseManager, LeasePolicy
from harness.distributed.model import LeaseState, TaskSpec, TaskState
from harness.distributed.store import SqliteStore


def spec(task_id: str = "t1", **kwargs) -> TaskSpec:
    values = {"role": "coder", "ram_mb": 256, "created_at": 100.0}
    values.update(kwargs)
    return TaskSpec(task_id=task_id, **values)


def test_two_sqlite_connections_cannot_claim_same_active_lease(tmp_path):
    db = tmp_path / "shared.sqlite"
    stores = [SqliteStore(db), SqliteStore(db)]
    barrier = Barrier(2, timeout=5)

    def acquire(index):
        barrier.wait()
        try:
            return LeaseManager(stores[index]).acquire("t1", f"n{index}", ram_mb=256, now=100.0)
        except LeaseError as exc:
            return str(exc)

    try:
        stores[0].create_task(spec(), now=100.0)
        with ThreadPoolExecutor(max_workers=2) as threads:
            results = list(threads.map(acquire, range(2)))
        assert results.count("task:already_leased") == 1
        assert [lease.epoch for lease in stores[1].active_leases()] == [1]
    finally:
        for store in stores:
            store.close()


def test_create_task_is_idempotent_and_conflicting_resubmit_is_refused(tmp_path):
    store = SqliteStore(tmp_path / "s.sqlite")
    first = store.create_task(spec(), now=100.0)
    again = store.create_task(spec(), now=200.0)
    assert (first.state, again.state) == (TaskState.PENDING, TaskState.PENDING)
    assert first.spec == again.spec
    with pytest.raises(DuplicateTaskError):
        store.create_task(spec(ram_mb=999), now=300.0)
    assert store.task_ids() == ["t1"]
    store.close()


def test_list_tasks_orders_by_creation_time(tmp_path):
    store = SqliteStore(tmp_path / "s.sqlite")
    store.create_task(spec("new", created_at=200.0), now=1.0)
    store.create_task(spec("old", created_at=100.0), now=2.0)
    assert [view.task_id for view in store.list_tasks()] == ["old", "new"]
    store.close()


def test_descendants_walk_the_parent_tree(tmp_path):
    store = SqliteStore(tmp_path / "s.sqlite")
    for task_id, parent in (("p", None), ("c1", "p"), ("g1", "c1"), ("c2", "p")):
        store.create_task(spec(task_id, parent_id=parent), now=1.0)
    assert sorted(store.descendants("p")) == ["c1", "c2", "g1"]
    assert sorted(store.descendants("c1")) == ["g1"]
    store.close()


def test_mark_running_increments_attempts_and_resets_on_recovery(tmp_path):
    store = SqliteStore(tmp_path / "s.sqlite")
    store.create_task(spec(), now=100.0)
    store.mark_running("t1", node_id="n", lease_id="l1", lease_epoch=1, resume_from=0, now=101.0)
    running = store.require_task("t1")
    assert running.state == TaskState.RUNNING and running.attempts == 1
    store.reset_to_pending("t1", reason="lease_expired", now=102.0)
    recovered = store.require_task("t1")
    assert recovered.state == TaskState.PENDING and recovered.attempts == 1
    assert recovered.lease_id is None
    # reset is a no-op unless the task is running
    store.reset_to_pending("t1", reason="again", now=103.0)
    assert store.require_task("t1").state == TaskState.PENDING
    store.close()


def test_checkpoint_persists_step_and_payload(tmp_path):
    store = SqliteStore(tmp_path / "s.sqlite")
    store.create_task(spec(), now=100.0)
    store.save_checkpoint("t1", 3, {"done": [1, 2]}, now=101.0)
    assert store.checkpoint_step("t1") == 3
    assert store.read_checkpoint("t1") == {"step": 3, "payload": {"done": [1, 2]}}
    assert store.require_task("t1").resume_from == 3
    store.close()


def test_checkpoint_never_regresses_when_a_stale_writer_reports_an_older_step(tmp_path):
    store = SqliteStore(tmp_path / "s.sqlite")
    store.create_task(spec(), now=100.0)
    store.save_checkpoint("t1", 3, {"writer": "new"}, now=101.0)
    store.save_checkpoint("t1", 1, {"writer": "stale"}, now=102.0)
    assert store.checkpoint_step("t1") == 3
    assert store.read_checkpoint("t1") == {"step": 3, "payload": {"writer": "new"}}
    assert store.require_task("t1").resume_from == 3
    store.close()


def test_effect_claimed_exactly_once_even_across_reopen(tmp_path):
    path = tmp_path / "s.sqlite"
    store = SqliteStore(path)
    store.create_task(spec(), now=1.0)
    assert store.claim_effect("t1", "step-0", now=1.0) is True
    assert store.claim_effect("t1", "step-0", now=2.0) is False
    store.close()
    reopened = SqliteStore(path)
    assert reopened.claim_effect("t1", "step-0", now=3.0) is False
    assert reopened.claim_effect("t1", "step-1", now=3.0) is True
    assert reopened.effects("t1") == ["step-0", "step-1"]
    reopened.close()


def test_worktree_files_roundtrip_and_delete(tmp_path):
    store = SqliteStore(tmp_path / "s.sqlite")
    store.create_task(spec(), now=1.0)
    digest = store.put_worktree_file("t1", "a/b.txt", b"hello", now=1.0)
    assert digest.startswith("sha256:")
    assert store.get_worktree_file("t1", "a/b.txt") == b"hello"
    assert store.list_worktree_files("t1") == [("a/b.txt", b"hello", digest)]
    assert store.delete_worktree_files("t1") == 1
    assert store.get_worktree_file("t1", "a/b.txt") is None
    store.close()


def test_finish_task_rejects_non_terminal_state(tmp_path):
    store = SqliteStore(tmp_path / "s.sqlite")
    store.create_task(spec(), now=1.0)
    with pytest.raises(StoreError):
        store.finish_task("t1", TaskState.RUNNING, now=2.0)
    store.close()


def test_lease_acquire_duplicate_and_epoch_fencing(tmp_path):
    store = SqliteStore(tmp_path / "s.sqlite")
    clock = FakeClock()
    store.create_task(spec(), now=clock())
    leases = LeaseManager(store, clock=clock, policy=LeasePolicy(ttl_s=10, heartbeat_s=2))
    first = leases.acquire("t1", "n1", ram_mb=256)
    assert first.epoch == 1 and first.state == LeaseState.ACTIVE
    with pytest.raises(LeaseError):
        leases.acquire("t1", "n2", ram_mb=256)
    leases.revoke(first.lease_id)
    clock.advance(1)
    second = leases.acquire("t1", "n2", ram_mb=256)
    assert second.epoch == 2 > first.epoch
    assert leases.verify("t1", first.lease_id, first.epoch) is False  # old worker fenced
    assert leases.verify("t1", second.lease_id, second.epoch) is True
    with pytest.raises(LeaseError):
        leases.renew(second.lease_id, epoch=first.epoch)
    store.close()


def test_lease_heartbeat_extends_expiry(tmp_path):
    store = SqliteStore(tmp_path / "s.sqlite")
    clock = FakeClock()
    store.create_task(spec(), now=clock())
    leases = LeaseManager(store, clock=clock, policy=LeasePolicy(ttl_s=10, heartbeat_s=2))
    lease = leases.acquire("t1", "n1", ram_mb=256)
    initial_expiry = lease.expires_at
    clock.advance(5)
    renewed = leases.renew(lease.lease_id, epoch=lease.epoch)
    assert renewed.expires_at == initial_expiry + 5
    clock.advance(6)  # past the original expiry but inside the renewed lease
    assert leases.verify("t1", lease.lease_id, lease.epoch) is True
    store.close()


def test_expired_lease_cannot_renew_and_is_swept(tmp_path):
    store = SqliteStore(tmp_path / "s.sqlite")
    clock = FakeClock()
    store.create_task(spec(), now=clock())
    leases = LeaseManager(store, clock=clock, policy=LeasePolicy(ttl_s=10, heartbeat_s=2))
    lease = leases.acquire("t1", "n1", ram_mb=256)
    clock.advance(11)
    with pytest.raises(LeaseError):
        leases.renew(lease.lease_id, epoch=lease.epoch)
    assert store.get_lease(lease.lease_id).state == LeaseState.EXPIRED
    # A renewed-active lease would be swept; a second acquire gets a newer epoch.
    second = leases.acquire("t1", "n2", ram_mb=256)
    assert second.epoch == lease.epoch + 1
    store.close()


def test_sweep_returns_overdue_leases_for_recovery(tmp_path):
    store = SqliteStore(tmp_path / "s.sqlite")
    clock = FakeClock()
    store.create_task(spec(), now=clock())
    leases = LeaseManager(store, clock=clock, policy=LeasePolicy(ttl_s=10, heartbeat_s=2))
    lease = leases.acquire("t1", "n1", ram_mb=256)
    clock.advance(20)
    expired = leases.sweep()
    assert [item.lease_id for item in expired] == [lease.lease_id]
    assert leases.sweep() == []
    assert leases.active("t1") is None
    store.close()


def test_release_and_revoke_are_idempotent(tmp_path):
    store = SqliteStore(tmp_path / "s.sqlite")
    clock = FakeClock()
    store.create_task(spec(), now=clock())
    leases = LeaseManager(store, clock=clock)
    lease = leases.acquire("t1", "n1", ram_mb=256)
    assert leases.release(lease.lease_id).state == LeaseState.RELEASED
    assert leases.release(lease.lease_id).state == LeaseState.RELEASED
    revoke = leases.acquire("t1", "n2", ram_mb=256)
    assert leases.revoke(revoke.lease_id).state == LeaseState.REVOKED
    assert leases.revoke(revoke.lease_id).state == LeaseState.REVOKED
    store.close()


def test_reserved_ram_and_slots_only_count_live_leases(tmp_path):
    store = SqliteStore(tmp_path / "s.sqlite")
    clock = FakeClock()
    for task_id in ("t1", "t2", "t3"):
        store.create_task(spec(task_id), now=clock())
    leases = LeaseManager(store, clock=clock, policy=LeasePolicy(ttl_s=10, heartbeat_s=2))
    leases.acquire("t1", "n1", ram_mb=100)
    leases.acquire("t2", "n1", ram_mb=200)
    lazy = leases.acquire("t3", "n2", ram_mb=50)
    clock.advance(11)
    assert leases.reserved_ram() == {}  # all measured leases are past expiry
    assert leases.active_slots() == {}
    assert store.get_lease(lazy.lease_id).state == LeaseState.ACTIVE  # not swept until asked
    leases.sweep()
    assert leases.reserved_ram() == {}
    store.close()


def test_lease_policy_rejects_heartbeat_not_shorter_than_ttl():
    with pytest.raises(LeaseError):
        LeasePolicy(ttl_s=5, heartbeat_s=5)
