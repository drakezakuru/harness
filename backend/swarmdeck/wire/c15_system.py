"""C15: StopBarrier и снимок системы."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, StrictBool, StrictStr

from swarmdeck.wire.c02_task import Hold
from swarmdeck.wire.types import ID, Epoch, Revision, Time


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class StopReason(StrEnum):
    owner_stop = "owner_stop"
    autostop_cost = "autostop_cost"
    autostop_policy = "autostop_policy"
    authority_loss = "authority_loss"


class BarrierState(StrEnum):
    requested = "requested"
    in_progress = "in_progress"
    stopped = "stopped"
    degraded = "degraded"


class AckState(StrEnum):
    stopped = "stopped"
    degraded = "degraded"


class StopAck(_Strict):
    participant: StrictStr
    stop_epoch: Epoch
    state: AckState
    pending_refs: list[ID]
    acknowledged_at: Time


class StopBarrier(_Strict):
    barrier_id: ID
    revision: Revision
    stop_epoch: Epoch
    restore_epoch: Epoch
    reason: StopReason
    state: BarrierState
    requested_at: Time
    completed_at: Time | None
    required_participants: list[StrictStr]
    acks: list[StopAck]
    system_hold_id: ID


class SystemSnapshot(_Strict):
    system_id: ID
    revision: Revision
    paused: StrictBool
    dispatch_ready: StrictBool
    stop_epoch: Epoch
    restore_epoch: Epoch
    stop_barrier: StopBarrier | None
    holds: list[Hold]
    readiness_id: ID | None


class StopPayload(_Strict):
    """Пустое тело: эпоху остановки назначает сервер."""


class ResumePayload(_Strict):
    barrier_id: ID


class RestoreResumePayload(_Strict):
    restore_id: ID


class AckPayload(_Strict):
    barrier_id: ID
    stop_epoch: Epoch
    state: AckState
    pending_refs: list[ID]
