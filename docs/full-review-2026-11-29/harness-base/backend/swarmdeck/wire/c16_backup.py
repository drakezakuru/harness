"""C16: BackupManifest (backup-1) и RestoreState. Секретных значений здесь нет — только ссылки."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, StrictBool, StrictStr

from swarmdeck.wire.types import ID, Count, Digest, Epoch, Sequence, Time


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Classification(StrEnum):
    owner_private = "owner_private"
    secret = "secret"


class VerificationState(StrEnum):
    staged = "staged"
    verified = "verified"
    failed = "failed"


class RestoreStatus(StrEnum):
    staged = "staged"
    verified_paused = "verified_paused"
    reconciliation_pending = "reconciliation_pending"
    ready_for_owner_resume = "ready_for_owner_resume"
    failed = "failed"


class BackupFile(_Strict):
    entry_ref: StrictStr
    content_digest: Digest
    bytes: Count
    classification: Classification


class ArtifactRef(_Strict):
    artifact_id: ID
    content_digest: Digest


class BackupManifest(_Strict):
    format_version: Literal["backup-1"] = "backup-1"
    backup_id: ID
    release_digest: Digest
    schema_revision: StrictStr
    contract_version: Literal["0.2"] = "0.2"
    crypto_version: StrictStr
    consistency_epoch: Epoch
    created_at: Time
    operation_watermark: Sequence
    outbox_watermark: Sequence
    files: list[BackupFile]
    artifact_refs: list[ArtifactRef] = []
    secret_material_refs: list[StrictStr] = []
    verification_state: VerificationState


class RestoreState(_Strict):
    restore_id: ID
    revision: Literal["1"] = "1"
    backup_id: ID
    restore_epoch: Epoch
    state: RestoreStatus
    paused: StrictBool = True
    dispatch_ready: StrictBool = False
    reconciliation_operation_ids: list[ID] = []
    verification_evidence_ids: list[ID] = []


RESTORE_REASON = "восстановление из резервной копии"  # причина паузы и карантина после восстановления
