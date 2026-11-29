"""C21: DTO точек возврата и честных квитанций отката."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

from swarmdeck.wire.types import ID, Count, Epoch, Revision, Time


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SkippedDomainDTO(_Strict):
    domain: StrictStr = Field(min_length=1, max_length=40)
    reason: StrictStr = Field(min_length=1, max_length=80)


class RollbackPointDTO(_Strict):
    schema_version: Literal["0.2"] = "0.2"
    rollback_point_id: ID
    revision: Revision
    scope: Literal["task", "run", "release", "system"]
    reason: StrictStr
    trigger: StrictStr
    trigger_operation_id: ID | None
    task_id: ID | None
    run_id: ID | None
    release_id: ID | None
    consistency_epoch: Epoch
    state: Literal["capturing", "ready", "invalid"]
    domains: list[StrictStr]
    manifest_artifact_id: ID | None
    db_watermark: Revision | None
    file_snapshot_ref: StrictStr | None
    bytes: Count
    inodes: Count
    expires_at: Time | None
    captured_at: Time
    consumed_by_revert_id: ID | None
    expected_revision: Revision


class RevertRequestDTO(_Strict):
    revert_id: ID
    rollback_point_id: ID
    expected_revision: Revision
    mode: Literal["safe", "full"] = "safe"


class RevertReceiptDTO(_Strict):
    schema_version: Literal["0.2"] = "0.2"
    revert_id: ID
    rollback_point_id: ID
    state: Literal["prepared", "applying", "reverted", "partial", "failed", "unknown"]
    reverted_domains: list[StrictStr]
    skipped_domains: list[SkippedDomainDTO]
    unreverted_effect_ids: list[ID]
    new_epoch: Epoch | None
    resumed_state: StrictStr
    operation_id: ID | None
    created_at: Time


class RollbackCaptureDTO(_Strict):
    scope: Literal["task", "run", "release", "system"]
    reason: StrictStr
    trigger: StrictStr
    trigger_operation_id: ID | None = None
    task_id: ID | None = None
    run_id: ID | None = None
    release_id: ID | None = None
    consistency_epoch: Epoch
    expected_revision: Revision
    domains: list[StrictStr]
    paths: list[StrictStr] = Field(default_factory=list)
    allowlist: list[StrictStr] = Field(default_factory=list)
    policy_enabled: StrictBool = True


class DomainManifest(_Strict):
    domain: StrictStr
    data: dict[str, Any]
