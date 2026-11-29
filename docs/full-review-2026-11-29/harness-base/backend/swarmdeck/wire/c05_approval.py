"""C05: OwnerApproval — согласие владельца на конкретное действие над конкретной версией цели."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, StrictStr

from swarmdeck.wire.types import ID, Digest, Revision, Time


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ApprovalKind(StrEnum):
    claim = "claim"
    verify_run = "verify_run"
    patch_accept = "patch_accept"
    deploy = "deploy"
    secret_export = "secret_export"
    restore_reconcile = "restore_reconcile"
    restore_resume = "restore_resume"
    revert = "revert"
    journal_export = "journal_export"
    telegram_publish = "telegram_publish"
    telegram_configure = "telegram_configure"


class ApprovalStatus(StrEnum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"
    expired = "expired"
    revoked = "revoked"
    consumed = "consumed"


class Decision(StrEnum):
    approve = "approve"
    reject = "reject"


# Тип цели определяется видом действия; миграция проверяет то же соответствие CHECK-ом.
TARGET_TYPES: dict[ApprovalKind, str] = {
    ApprovalKind.claim: "offer_revision",
    ApprovalKind.verify_run: "verification_request",
    ApprovalKind.patch_accept: "patch",
    ApprovalKind.deploy: "release",
    ApprovalKind.secret_export: "credential",
    ApprovalKind.restore_reconcile: "restore",
    ApprovalKind.restore_resume: "restore",
    ApprovalKind.revert: "rollback_point",
    ApprovalKind.journal_export: "session_run",
    ApprovalKind.telegram_publish: "telegram_effect",
    ApprovalKind.telegram_configure: "telegram_effect",
}


class TargetRef(_Strict):
    type: StrictStr
    id: ID


class OwnerApproval(_Strict):
    approval_id: ID
    revision: Revision
    owner_id: ID
    action_kind: ApprovalKind
    target_ref: TargetRef
    target_revision: Revision
    payload_hash: Digest
    expires_at: Time
    status: ApprovalStatus
    consumed_by_operation_id: ID | None
    created_at: Time


class ApprovalDecisionPayload(_Strict):
    """Payload команды решения; идёт на ожидаемую revision согласия."""

    decision: Decision
