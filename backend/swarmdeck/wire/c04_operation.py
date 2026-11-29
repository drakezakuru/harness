"""C04: ExternalOperation и Attempt — read-DTO. Внутренние remote-ссылки наружу не выдаются."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, StrictStr

from swarmdeck.wire.enums import (
    AttemptOutcome,
    AttemptState,
    OperationKind,
    OperationSafety,
    OperationState,
    Sent,
)
from swarmdeck.wire.types import ID, Count, Digest, Revision, Time


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Attempt(_Strict):
    attempt_id: ID
    operation_id: ID
    attempt_no: Count
    run_id: ID | None
    state: AttemptState
    outcome: AttemptOutcome | None
    sent: Sent
    source_id: ID | None
    source_revision: Revision | None
    price_revision: Revision | None
    reservation_id: ID | None
    provider_request_ref: StrictStr | None
    started_at: Time
    finished_at: Time | None
    accounting_revision: Revision


class ExternalOperation(_Strict):
    operation_id: ID
    revision: Revision
    task_id: ID | None
    origin_run_id: ID | None
    approval_id: ID | None
    result_artifact_id: ID | None
    logical_action_key: StrictStr
    kind: OperationKind
    safety: OperationSafety
    arguments_hash: Digest
    source_revision: Revision | None
    state: OperationState
    outcome_evidence_id: ID | None
    unknown_reason: StrictStr | None
    attempt_ids: list[ID]
