"""Настоящее согласие владельца на claim для тестов harvested-зоны (синтетика): запись в C05, а не «непустая строка»."""

from __future__ import annotations

import uuid
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.services import approvals
from swarmdeck.services.credentials import ClaimApproval
from swarmdeck.wire.c05_approval import ApprovalKind


async def make_claim_approval(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID | None = None,
    kind: ApprovalKind = ApprovalKind.claim,
    approved: bool = True,
    ttl: timedelta = approvals.DEFAULT_TTL,
    operation_id: uuid.UUID | None = None,
) -> ClaimApproval:
    owner = owner_id or uuid.uuid4()
    target_id = uuid.uuid4()
    target = approvals.ActionTarget(
        action_kind=kind,
        target_id=target_id,
        target_revision=1,
        payload_hash=approvals.hash_action(kind, target_id, 1, {"fixture": "claim"}),
    )
    row = await approvals.create_approval(session, owner_id=owner, target=target, ttl=ttl, approved=approved)
    return ClaimApproval(
        owner_id=owner, approval_id=row.approval_id, target=target, operation_id=operation_id or uuid.uuid4()
    )
