"""Fenced leases with TTL, heartbeat renewal and restart-safe expiry.

A lease is the right to execute one task on one node for one epoch. Epochs only
move forward, so a completion from a process that lost its lease is fenced out
even if it arrives late. Expiry is the only mechanism that turns a silent node
into recoverable work: the task goes back to ``pending`` and keeps its checkpoint.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from harness.distributed.errors import LeaseError
from harness.distributed.model import Lease, LeaseState
from harness.distributed.store import SqliteStore

DEFAULT_TTL_S = 30.0
DEFAULT_HEARTBEAT_S = 5.0


@dataclass(frozen=True)
class LeasePolicy:
    ttl_s: float = DEFAULT_TTL_S
    heartbeat_s: float = DEFAULT_HEARTBEAT_S

    def __post_init__(self) -> None:
        for name, value in (("ttl_s", self.ttl_s), ("heartbeat_s", self.heartbeat_s)):
            if type(value) not in (int, float) or isinstance(value, bool) or not value > 0:
                raise LeaseError(f"{name}:invalid")
        if self.heartbeat_s >= self.ttl_s:
            raise LeaseError("heartbeat:not_shorter_than_ttl")


class LeaseManager:
    def __init__(self, store: SqliteStore, *, clock: Callable[[], float] = time.time,
                 policy: LeasePolicy | None = None) -> None:
        self._store = store
        self._clock = clock
        self._policy = policy or LeasePolicy()

    @property
    def policy(self) -> LeasePolicy:
        return self._policy

    def acquire(self, task_id: str, node_id: str, *, ram_mb: int, now: float | None = None) -> Lease:
        stamp = self._clock() if now is None else float(now)
        if type(ram_mb) is not int or ram_mb <= 0:
            raise LeaseError("ram_mb:invalid")
        with self._store.write_transaction():
            active = self._store.active_lease(task_id)
            if active is not None:
                raise LeaseError("task:already_leased")
            epoch = self._store.next_epoch(task_id)
            lease = Lease(
                lease_id="lease-" + uuid.uuid4().hex,
                task_id=task_id,
                node_id=node_id,
                epoch=epoch,
                issued_at=stamp,
                expires_at=stamp + self._policy.ttl_s,
                ram_mb=ram_mb,
                state=LeaseState.ACTIVE,
            )
            self._store.insert_lease(lease)
            return lease

    def renew(self, lease_id: str, *, epoch: int, now: float | None = None) -> Lease:
        with self._store.write_transaction():
            stamp = self._clock() if now is None else float(now)
            lease = self._store.get_lease(lease_id)
            if lease is None:
                raise LeaseError("lease:not_found")
            if lease.state != LeaseState.ACTIVE:
                raise LeaseError("lease:inactive")
            if type(epoch) is not int or epoch != lease.epoch:
                raise LeaseError("lease:stale_epoch")
            if lease.expires_at > stamp:
                return self._store.renew_lease(lease_id, expires_at=max(lease.expires_at, stamp + self._policy.ttl_s))
            self._store.set_lease_state(lease_id, LeaseState.EXPIRED, now=stamp)
        raise LeaseError("lease:expired")

    def release(self, lease_id: str, *, now: float | None = None) -> Lease:
        return self._settle(lease_id, LeaseState.RELEASED, now=now)

    def revoke(self, lease_id: str, *, now: float | None = None) -> Lease:
        return self._settle(lease_id, LeaseState.REVOKED, now=now)

    def _settle(self, lease_id: str, state: LeaseState, *, now: float | None) -> Lease:
        stamp = self._clock() if now is None else float(now)
        with self._store.write_transaction():
            lease = self._store.get_lease(lease_id)
            if lease is None:
                raise LeaseError("lease:not_found")
            if lease.state != LeaseState.ACTIVE:
                return lease  # idempotent release/revoke
            return self._store.set_lease_state(lease_id, state, now=stamp)

    def sweep(self, *, now: float | None = None) -> list[Lease]:
        """Expire overdue leases. Returns them so the caller can recover the tasks."""
        stamp = self._clock() if now is None else float(now)
        return self._store.expire_leases(now=stamp)

    def verify(self, task_id: str, lease_id: str, epoch: int, *, now: float | None = None) -> bool:
        """Fencing check before accepting any completion or execution step."""
        stamp = self._clock() if now is None else float(now)
        lease = self._store.get_lease(lease_id)
        return (
            lease is not None
            and lease.task_id == task_id
            and lease.epoch == epoch
            and lease.state == LeaseState.ACTIVE
            and lease.expires_at > stamp
        )

    def active(self, task_id: str) -> Lease | None:
        return self._store.active_lease(task_id)

    def reserved_ram(self, *, now: float | None = None) -> dict[str, int]:
        stamp = self._clock() if now is None else float(now)
        result: dict[str, int] = {}
        for lease in self._store.active_leases():
            if lease.expires_at <= stamp:
                continue
            result[lease.node_id] = result.get(lease.node_id, 0) + lease.ram_mb
        return result

    def active_slots(self, *, now: float | None = None) -> dict[str, int]:
        stamp = self._clock() if now is None else float(now)
        result: dict[str, int] = {}
        for lease in self._store.active_leases():
            if lease.expires_at <= stamp:
                continue
            result[lease.node_id] = result.get(lease.node_id, 0) + 1
        return result
