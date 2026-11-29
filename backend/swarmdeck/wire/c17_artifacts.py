"""C17: DTO артефакта, закрепления и защищённого файла."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, StrictStr

from swarmdeck.wire.types import ID, Count, Digest, Revision, Time


class ArtifactClassification(StrEnum):
    owner_private = "owner_private"
    model_safe = "model_safe"
    secret = "secret"


class ArtifactState(StrEnum):
    staged = "staged"
    available = "available"
    quarantined = "quarantined"
    deleted = "deleted"


class PinKind(StrEnum):
    favorite = "favorite"
    outbox = "outbox"
    operation = "operation"
    active_task = "active_task"
    backup = "backup"
    journal = "journal"
    rollback_point = "rollback_point"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RetentionPin(_Strict):
    kind: PinKind
    ref_id: ID


class Artifact(_Strict):
    artifact_id: ID
    revision: Revision
    owner_id: ID
    task_id: ID | None
    content_digest: Digest
    bytes: Count
    mime_type: StrictStr
    classification: ArtifactClassification
    state: ArtifactState
    derived_from: ID | None
    retention_pins: list[RetentionPin]
    created_at: Time


class FileMetadata(_Strict):
    file_id: ID
    root_id: ID
    revision: Revision
    relative_name: StrictStr
    content_digest: Digest
    bytes: Count
    classification: ArtifactClassification
    allowed_actions: list[StrictStr]


__all__ = [
    "Artifact",
    "ArtifactClassification",
    "ArtifactState",
    "FileMetadata",
    "PinKind",
    "RetentionPin",
]
