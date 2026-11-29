"""Настройка доверия владельца к claim; без выполнения claim."""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import execute, parse_payload, read_envelope, require_revision
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import owner_settings
from swarmdeck.services.commands import Outcome
from swarmdeck.wire.types import rev_to_int

router = APIRouter()


class ClaimTrustOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"] = "0.2"
    mode: Literal["auto", "confirm"]
    revision: str
    updated_at: str


class ClaimTrustPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["auto", "confirm"]


@router.get("/api/settings/claim-trust", response_model=ClaimTrustOut)
async def get_claim_trust(request: Request, auth: AuthContext = Depends(authenticate)) -> ClaimTrustOut:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        settings = await owner_settings.get_claim_trust(session)
    return ClaimTrustOut(**settings.as_dict())


@router.patch("/api/settings/claim-trust")
async def patch_claim_trust(request: Request, auth: AuthContext = Depends(authenticate)):
    owner_id = owner_of(auth)
    envelope = await read_envelope(request)
    expected_revision = rev_to_int(require_revision(envelope))
    payload = parse_payload(ClaimTrustPayload, envelope)

    async def handler(session) -> Outcome:
        settings = await owner_settings.set_claim_trust(
            session,
            payload.mode,
            expected_revision=expected_revision,
            actor_id=owner_id,
            correlation_id=uuid.UUID(request.state.correlation_id),
        )
        return Outcome(
            entity_type="system",
            entity_id=uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/claim-trust-settings"),
            revision=settings.revision,
            result=settings.as_dict(),
        )

    return await execute(
        request,
        auth=auth,
        command_kind="owner.claim_trust.set",
        target_scope="owner:settings:claim-trust",
        target_id=uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/claim-trust-settings"),
        envelope=envelope,
        payload=payload,
        handler=handler,
    )
