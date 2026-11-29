"""Версионированные контракты интерфейсов H-API v1 (этап 1 плана 05).

Здесь фиксируются точные формы вызовов worker/CLI/панели и соответствие
``Operation`` → маршрут. Тела команд переиспользуют существующие DTO C02 и
``wire.harness_operations``: контракт не создаёт второй набор полей, а только
надевает их версией и объявляет, кому какой вызов разрешён.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
    model_validator,
)

from swarmdeck.contracts.auth import ALLOWED_OPERATIONS, CallerKind
from swarmdeck.contracts.events import EVENT_TYPES, EventEnvelopeV1
from swarmdeck.contracts.operations import MUTATIONS, Operation
from swarmdeck.contracts.registry import CONTRACTS
from swarmdeck.contracts.version import CONTRACT_VERSION
from swarmdeck.wire.c02_commands import (
    CancelPayload,
    CreateTaskPayload,
    PausePayload,
    ResumePayload,
)
from swarmdeck.wire.c02_task import TaskSnapshot
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_validation
from swarmdeck.wire.harness_operations import (
    PRESETS,
    CheckPayload,
    CleanupExecutePayload,
    CleanupPreviewPayload,
)
from swarmdeck.wire.types import ID, Count, Cursor, Revision, Time, text_max

_PRESET_VALUES = frozenset(PRESETS)


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class VersionedContract(_Contract):
    schema_version: Literal["1.0.0"] = CONTRACT_VERSION


class CommandRequestV1(VersionedContract):
    command_id: ID
    expected_revision: Revision | None = None


class TaskCreateRequestV1(CommandRequestV1):
    payload: CreateTaskPayload


class TaskReadRequestV1(VersionedContract):
    task_id: ID


class PauseRequestV1(CommandRequestV1):
    payload: PausePayload


class ResumeRequestV1(CommandRequestV1):
    payload: ResumePayload


class CancelRequestV1(CommandRequestV1):
    payload: CancelPayload


class SteerRequestV1(VersionedContract):
    """Форма действующего ``POST /tasks/{task_id}/steer``: ``override_id`` — ключ идемпотентности клиента."""

    task_id: ID
    text: text_max(4000)
    kind: Literal["steer"] = "steer"
    override_id: ID | None = None

    @field_validator("text")
    @classmethod
    def non_empty_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("empty_text")
        return value


class ReplayRequestV1(VersionedContract):
    """Replay — новая задача из старой, а не продолжение прерванной сессии."""

    task_id: ID
    model: text_max(120)


class EventsSubscribeRequestV1(VersionedContract):
    task_id: ID
    cursor: Cursor | None = None
    limit: StrictInt = Field(default=100, ge=1, le=100)
    event_types: list[str] = Field(default_factory=list, max_length=len(EVENT_TYPES))

    @field_validator("event_types")
    @classmethod
    def known_event_types(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values) or any(value not in EVENT_TYPES for value in values):
            raise ValueError("unknown_event_type")
        return values


class EventsPageV1(VersionedContract):
    events: list[EventEnvelopeV1]
    next_cursor: Cursor | None = None
    has_more: StrictBool

    @model_validator(mode="after")
    def cursor_matches_more(self) -> EventsPageV1:
        if self.has_more != (self.next_cursor is not None):
            raise ValueError("cursor_does_not_match_has_more")
        return self


class NodeProfileRequestV1(VersionedContract):
    node_id: ID


class NodeProfileV1(VersionedContract):
    """read-контракт профиля узла: отпечаток SSH и метрики с моментом наблюдения."""

    node_id: ID
    ssh_fingerprint: StrictStr = Field(
        pattern=r"^(SHA256:[A-Za-z0-9+/]{43}|[0-9a-f]{2}(:[0-9a-f]{2}){15})$", max_length=128
    )
    cpu_millicores: Count
    ram_bytes: Count
    disk_bytes: Count
    observed_at: Time
    stale: StrictBool
    source: Literal["observed", "declared"]


class WorkerCheckRequestV1(VersionedContract):
    node_id: ID
    payload: CheckPayload

    @model_validator(mode="after")
    def known_preset(self) -> WorkerCheckRequestV1:
        if self.payload.preset not in _PRESET_VALUES:
            raise ValueError("unknown_preset")
        return self


class WorkerCleanRequestV1(VersionedContract):
    node_id: ID
    phase: Literal["preview", "execute"]
    payload: CleanupPreviewPayload | CleanupExecutePayload

    @model_validator(mode="after")
    def phase_matches_payload(self) -> WorkerCleanRequestV1:
        expected = CleanupPreviewPayload if self.phase == "preview" else CleanupExecutePayload
        if not isinstance(self.payload, expected):
            raise ValueError("phase_payload_mismatch")
        return self


class CommandAcceptedV1(VersionedContract):
    command_id: ID
    operation: Operation
    accepted: StrictBool = True
    replayed: StrictBool = False


class TaskSnapshotV1(VersionedContract):
    task: TaskSnapshot


class OperationAcceptedV1(VersionedContract):
    """``accepted`` — не завершение: итог читается отдельно по ``operation_id``."""

    operation: Operation
    operation_id: ID
    state: Literal["queued"] = "queued"


class CleanupPreviewV1(VersionedContract):
    node_id: ID
    preview_digest: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    candidates: list[text_max(512)]
    dry_run: StrictBool = True


@dataclass(frozen=True)
class InterfaceSpec:
    operation: Operation
    method: str
    route: str
    request: type[BaseModel]
    response: type[BaseModel] | None
    mutation: bool
    callers: frozenset[CallerKind]

    def describe(self) -> dict[str, Any]:
        return {
            "operation": self.operation.value,
            "method": self.method,
            "route": self.route,
            "request": self.request.__name__,
            "response": self.response.__name__ if self.response else None,
            "mutation": self.mutation,
            "callers": sorted(caller.value for caller in self.callers),
            "version": CONTRACT_VERSION,
        }


def _spec(
    operation: Operation,
    method: str,
    route: str,
    request: type[BaseModel],
    response: type[BaseModel] | None = None,
) -> InterfaceSpec:
    return InterfaceSpec(
        operation=operation,
        method=method,
        route=route,
        request=request,
        response=response,
        mutation=operation in MUTATIONS,
        callers=frozenset(
            caller for caller, operations in ALLOWED_OPERATIONS.items() if operation in operations
        ),
    )


INTERFACES: dict[Operation, InterfaceSpec] = {
    spec.operation: spec
    for spec in (
        _spec(Operation.task_create, "POST", "/api/tasks", TaskCreateRequestV1, CommandAcceptedV1),
        _spec(Operation.task_read, "GET", "/api/tasks/{task_id}", TaskReadRequestV1, TaskSnapshotV1),
        _spec(Operation.task_steer, "POST", "/tasks/{task_id}/steer", SteerRequestV1, CommandAcceptedV1),
        _spec(Operation.task_pause, "POST", "/api/tasks/{task_id}/pause", PauseRequestV1, CommandAcceptedV1),
        _spec(Operation.task_resume, "POST", "/api/tasks/{task_id}/resume", ResumeRequestV1, CommandAcceptedV1),
        _spec(Operation.task_replay, "POST", "/tasks/{task_id}/replay", ReplayRequestV1, CommandAcceptedV1),
        _spec(Operation.task_cancel, "POST", "/api/tasks/{task_id}/cancel", CancelRequestV1, CommandAcceptedV1),
        _spec(Operation.events_subscribe, "GET", "/api/tasks/{task_id}/events", EventsSubscribeRequestV1, EventsPageV1),
        _spec(Operation.node_profile, "GET", "/api/roy/nodes/{node_id}", NodeProfileRequestV1, NodeProfileV1),
        _spec(Operation.worker_check, "POST", "/api/harness/servers/{server_id}/checks", WorkerCheckRequestV1, OperationAcceptedV1),
        _spec(Operation.worker_clean, "POST", "/api/harness/servers/{server_id}/cleanup/preview", WorkerCleanRequestV1, CleanupPreviewV1),
    )
}


def parse_operation(value: str | Operation) -> Operation:
    if isinstance(value, Operation):
        return value
    try:
        return Operation(value)
    except ValueError as exc:
        raise SwarmError(ErrorCode.validation_error) from exc


def interface(operation: str | Operation) -> InterfaceSpec:
    return INTERFACES[parse_operation(operation)]


def validate_request(operation: str | Operation, raw: dict[str, Any]) -> BaseModel:
    spec = interface(operation)
    try:
        return spec.request.model_validate(raw)
    except ValidationError as exc:
        raise error_from_validation(exc) from exc


def validate_response(operation: str | Operation, raw: dict[str, Any]) -> BaseModel:
    spec = interface(operation)
    if spec.response is None:
        raise SwarmError(ErrorCode.unsupported_feature)
    try:
        return spec.response.model_validate(raw)
    except ValidationError as exc:
        raise error_from_validation(exc) from exc


for _spec_item in INTERFACES.values():
    _key = _spec_item.operation.value.replace(".", "_")
    CONTRACTS.register(f"interfaces.{_key}.v1.request", _spec_item.request)
    if _spec_item.response is not None:
        CONTRACTS.register(f"interfaces.{_key}.v1.response", _spec_item.response)
CONTRACTS.register("events.page.v1", EventsPageV1)


__all__ = [
    "INTERFACES",
    "CommandAcceptedV1",
    "EventsPageV1",
    "InterfaceSpec",
    "NodeProfileV1",
    "OperationAcceptedV1",
    "TaskSnapshotV1",
    "interface",
    "parse_operation",
    "validate_request",
    "validate_response",
]
