"""C01/AGENT-03: DTO промптов — версия, указатель, неизменяемый bundle (Wire v0.2, `PromptBundle`)."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from swarmdeck.wire.types import ID, Digest, Revision, Time


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PromptKind(StrEnum):
    common = "common"
    role = "role"
    subrole = "subrole"


class PromptVersion(_Strict):
    version_id: ID
    kind: PromptKind
    name: str
    version_no: int
    content_digest: Digest
    author_id: ID
    note: str | None
    rollback_of: ID | None
    created_at: Time


class PromptPointer(_Strict):
    pointer_id: ID
    kind: PromptKind
    name: str
    revision: Revision
    version: PromptVersion


class PromptBundle(_Strict):
    bundle_id: ID
    revision: Revision
    common_version_id: ID
    role_version_id: ID
    subrole_version_id: ID | None
    content_digest: Digest
    policy_revision: Revision


__all__ = ["PromptBundle", "PromptKind", "PromptPointer", "PromptVersion"]
