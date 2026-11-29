"""Wire DTO операций harness на сервере (A3): worker, проверочные пресеты, cleanup.

Команды C0 принимают операцию (`accepted`, HTTP 202); итог читается отдельным GET по `operation_id`. В DTO нет абсолютных путей
сервера и секретов: `cwd_ref`/`stdout_ref`/`stderr_ref` — ссылки относительно корня реестра.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from swarmdeck.wire.types import ID, Revision, Time

PRESETS = ("pytest", "typecheck", "test", "build", "git-status", "git-diff")
GIT_PRESETS = ("git-status", "git-diff")
WORKER_ACTIONS = ("start", "stop", "restart")
DEFAULT_DEADLINE_S = 120
MAX_DEADLINE_S = 600
MAX_KEEP = 100


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class WorkerPayload(_Strict):
    action: Literal["start", "stop", "restart"]


class CheckPayload(_Strict):
    """`workspace_revision` — активная ревизия входа (нет — новейшая не снятая ревизия узла); `run_id` (только git-пресеты) накладывает результат прогона на копию."""

    preset: Literal["pytest", "typecheck", "test", "build", "git-status", "git-diff"]
    workspace_revision: StrictStr | None = Field(default=None, min_length=1, max_length=128)
    run_id: ID | None = None
    deadline_s: StrictInt = Field(default=DEFAULT_DEADLINE_S, ge=1, le=MAX_DEADLINE_S)


class CleanupPreviewPayload(_Strict):
    keep: StrictInt = Field(default=3, ge=0, le=MAX_KEEP)


class CleanupExecutePayload(_Strict):
    preview_digest: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")


class OperationView(_Strict):
    operation_id: ID
    server_id: ID
    kind: StrictStr
    state: Literal["queued", "running", "completed", "failed", "unknown"]
    revision: Revision
    workspace_revision: StrictStr | None
    input_digest: StrictStr | None
    cwd_ref: StrictStr | None
    argv: list[StrictStr]
    deadline_s: StrictInt | None
    observation: dict[str, Any]
    stdout_ref: StrictStr | None
    stderr_ref: StrictStr | None
    artifacts: list[dict[str, Any]]
    exit_status: StrictInt | None
    error_code: StrictStr | None
    attempts: StrictInt
    retry_evidence: list[dict[str, Any]]
    preview_id: ID | None
    queued_at: Time
    started_at: Time | None
    finished_at: Time | None
    coalesced: bool = False


class OperationEnvelope(_Strict):
    schema_version: Literal["0.2"] = "0.2"
    data: OperationView


class CapabilityView(_Strict):
    supported: bool
    reason: StrictStr | None = None


class WorkerStatus(_Strict):
    supported: bool
    state: Literal["active", "inactive", "failed", "activating", "deactivating", "unavailable", "unknown"]
    observed_at: Time | None
    detail: StrictStr | None = None


class NodeOperationsView(_Strict):
    """Раздельные источники: наблюдение службы, возможности пресетов и cleanup. `unavailable` ≠ `inactive`."""

    server_id: ID
    measured_at: Time
    worker: WorkerStatus
    checks: CapabilityView
    presets: list[StrictStr]
    cleanup: CapabilityView


class NodeOperationsEnvelope(_Strict):
    schema_version: Literal["0.2"] = "0.2"
    data: NodeOperationsView


def wire_time(value: datetime | None) -> str | None:
    """Время по Wire v0.2: UTC, ровно шесть знаков доли секунды."""
    if value is None:
        return None
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
