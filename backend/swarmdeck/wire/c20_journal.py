"""C20: строгие DTO журнала сессий; payload доступен только через ссылки C17."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

from swarmdeck.wire.enums import ResultOutcome, Role
from swarmdeck.wire.types import ID, Count, Digest, Epoch, Revision, Sequence, Time


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SessionRunDTO(_Strict):
    schema_version: Literal["0.2"] = "0.2"
    session_id: ID
    task_id: ID
    run_id: ID
    run_epoch: Epoch
    parent_session_id: ID | None
    root_task_id: ID
    role: Role
    subrole: StrictStr | None
    adapter: dict[str, Any]
    prompt_bundle_id: ID | None
    prompt_bundle_revision: Revision | None
    started_at: Time
    finished_at: Time | None
    outcome: ResultOutcome | None
    entry_count: Count
    first_seq: Sequence | None
    last_seq: Sequence | None
    entries_truncated: StrictBool
    transcript_artifact_id: ID | None
    last_rollback_point_id: ID | None
    retention_class: Literal["standard", "pinned"]
    created_at: Time


class JournalEntryDTO(_Strict):
    schema_version: Literal["0.2"] = "0.2"
    entry_id: ID
    session_id: ID
    seq: Sequence
    kind: StrictStr = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")
    occurred_at: Time
    actor_run_id: ID | None
    operation_id: ID | None
    attempt_id: ID | None
    summary: StrictStr
    payload_artifact_id: ID | None
    payload_digest: Digest | None
    payload_bytes: Count | None
    payload_truncated: StrictBool
    classification: StrictStr = Field(min_length=1, max_length=40)
    redaction_state: Literal["none", "partial", "full"]
    correlation_id: ID


class JournalPageDTO(_Strict):
    schema_version: Literal["0.2"] = "0.2"
    session: SessionRunDTO
    entries: list[JournalEntryDTO]
    after_seq: Sequence
    next_after_seq: Sequence | None
    first_seq: Sequence | None
    last_seq: Sequence | None
    entries_truncated: StrictBool


class JournalExportDTO(_Strict):
    schema_version: Literal["0.2"] = "0.2"
    session: SessionRunDTO
    entries: list[JournalEntryDTO]


class JournalEntryCreateDTO(_Strict):
    kind: StrictStr = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")
    actor_run_id: ID | None = None
    operation_id: ID | None = None
    attempt_id: ID | None = None
    summary: StrictStr
    payload_artifact_id: ID | None = None
    payload_digest: Digest | None = None
    payload_bytes: Count | None = None
    payload_truncated: StrictBool = False
    classification: StrictStr = Field(default="model_safe", min_length=1, max_length=40)
    redaction_state: Literal["none", "partial", "full"] = "none"
    correlation_id: ID
