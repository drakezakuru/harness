"""C01: безопасные DTO lease и эфемерный результат запуска."""

from __future__ import annotations

from dataclasses import dataclass, field

from pydantic import BaseModel, ConfigDict, StrictBool

from swarmdeck.wire.enums import LeaseState, RunStatus
from swarmdeck.wire.types import ID, Epoch, Revision, Time


class WireModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TaskRunLease(WireModel):
    lease_id: ID
    task_id: ID
    run_id: ID
    holder_id: ID
    run_epoch: Epoch
    leader_epoch: Epoch
    stop_epoch: Epoch
    restore_epoch: Epoch
    policy_revision: Revision
    state: LeaseState
    issued_at: Time
    expires_at: Time
    capabilities: list[str]


class AuthenticatedRun(WireModel):
    run_id: ID
    task_id: ID
    task_revision: Revision
    run_epoch: Epoch
    leader_epoch: Epoch
    stop_epoch: Epoch
    restore_epoch: Epoch
    capabilities: list[str]
    lease_expires_at: Time
    status: RunStatus


class HeartbeatResponse(WireModel):
    lease_expires_at: Time
    task_revision: Revision
    run_epoch: Epoch
    stop_epoch: Epoch


class SystemControlSnapshot(WireModel):
    paused: StrictBool
    pause_reason: str | None
    stop_epoch: Epoch
    restore_epoch: Epoch
    restore_id: ID | None
    dispatch_ready: StrictBool
    revision: Revision
    updated_at: Time


@dataclass(frozen=True, slots=True, repr=False)
class StartedTaskRun:
    """Секретный одноразовый bootstrap; не DTO для логов или постоянного хранения."""

    task_id: str
    run_id: str
    lease_id: str
    run_epoch: str
    lease_expires_at: str
    run_token: str = field(repr=False)

    def __repr__(self) -> str:
        return (
            "StartedTaskRun(task_id="
            f"{self.task_id!r}, run_id={self.run_id!r}, lease_id={self.lease_id!r}, "
            f"run_epoch={self.run_epoch!r}, lease_expires_at={self.lease_expires_at!r}, "
            "run_token=<redacted>)"
        )


__all__ = [
    "AuthenticatedRun",
    "HeartbeatResponse",
    "StartedTaskRun",
    "SystemControlSnapshot",
    "TaskRunLease",
]
