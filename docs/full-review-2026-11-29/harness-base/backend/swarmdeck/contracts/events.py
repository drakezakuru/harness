"""Версионированные контракты событий H-API v1 (этап 1 плана 05).

Событие — Immutable-конверт с монотонным ``sequence`` (cursor/reconnect) и
дискриминированным типом ``event_type``. Тело события типизировано: сервер не
должен expiry/steer/cancel «по названию», каждое подтверждение — отдельный тип.
Типы и примитивы берутся из ``wire``; здесь нет второго набора ID/версий/статусов.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from swarmdeck.contracts.auth import CallerKind
from swarmdeck.contracts.registry import CONTRACTS
from swarmdeck.contracts.version import CONTRACT_VERSION
from swarmdeck.wire.enums import ResultOutcome, Role, TaskState
from swarmdeck.wire.types import (
    ID,
    Count,
    Digest,
    Epoch,
    Revision,
    Sequence,
    Time,
    text_max,
)

Short = text_max(512)
Summary = text_max(4096)


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TaskCreatedPayload(_Contract):
    event_type: Literal["task.created"] = "task.created"
    role: Role
    execution: Literal["default", "harness"]
    workspace_revision: Revision | None = None


class TaskStateChangedPayload(_Contract):
    event_type: Literal["task.state_changed"] = "task.state_changed"
    from_state: TaskState
    to_state: TaskState
    reason: Short | None = None


class RunStartedPayload(_Contract):
    event_type: Literal["run.started"] = "run.started"
    run_epoch: Epoch
    runtime_session_id: ID | None = None


class RunHeartbeatPayload(_Contract):
    event_type: Literal["run.heartbeat"] = "run.heartbeat"
    run_epoch: Epoch
    lease_expires_at: Time


class RunFinishedPayload(_Contract):
    event_type: Literal["run.finished"] = "run.finished"
    run_epoch: Epoch
    outcome: ResultOutcome
    summary: Summary | None = None


class SteerAcceptedPayload(_Contract):
    event_type: Literal["steer.accepted"] = "steer.accepted"
    override_id: ID
    target_run_epoch: Epoch


class SteerDeliveredPayload(_Contract):
    event_type: Literal["steer.delivered"] = "steer.delivered"
    override_id: ID
    target_run_epoch: Epoch


class SteerAppliedPayload(_Contract):
    event_type: Literal["steer.applied"] = "steer.applied"
    override_id: ID
    target_run_epoch: Epoch


class CancelRequestedPayload(_Contract):
    event_type: Literal["cancel.requested"] = "cancel.requested"
    requested_by: CallerKind
    reason: Short | None = None


class CancelAckPayload(_Contract):
    event_type: Literal["cancel.ack"] = "cancel.ack"
    exited: StrictBool
    observed_at: Time


class RevisionActivatedPayload(_Contract):
    event_type: Literal["revision.activated"] = "revision.activated"
    revision: Revision
    digest: Digest


class NodeMetricsPayload(_Contract):
    event_type: Literal["node.metrics"] = "node.metrics"
    node_id: ID
    cpu_millicores: Count
    ram_bytes: Count
    disk_bytes: Count
    observed_at: Time


EventPayload = Annotated[
    TaskCreatedPayload
    | TaskStateChangedPayload
    | RunStartedPayload
    | RunHeartbeatPayload
    | RunFinishedPayload
    | SteerAcceptedPayload
    | SteerDeliveredPayload
    | SteerAppliedPayload
    | CancelRequestedPayload
    | CancelAckPayload
    | RevisionActivatedPayload
    | NodeMetricsPayload,
    Field(discriminator="event_type"),
]

EVENT_TYPES = (
    "task.created",
    "task.state_changed",
    "run.started",
    "run.heartbeat",
    "run.finished",
    "steer.accepted",
    "steer.delivered",
    "steer.applied",
    "cancel.requested",
    "cancel.ack",
    "revision.activated",
    "node.metrics",
)


class EventEnvelopeV1(_Contract):
    schema_version: Literal["1.0.0"] = CONTRACT_VERSION
    event_id: ID
    sequence: Sequence
    occurred_at: Time
    correlation_id: ID
    event: EventPayload
    task_id: ID | None = None
    run_id: ID | None = None
    session_id: ID | None = None

    @property
    def event_type(self) -> str:
        return self.event.event_type


CONTRACTS.register("events.envelope.v1", EventEnvelopeV1)


__all__ = [
    "EVENT_TYPES",
    "EventEnvelopeV1",
    "EventPayload",
]
