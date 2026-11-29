"""Настройки тихих часов и дайджеста уведомлений владельца."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import execute, parse_payload, read_envelope, require_revision
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import owner_settings
from swarmdeck.services.commands import Outcome
from swarmdeck.wire.types import rev_to_int

router = APIRouter()
_ENTITY_ID = uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/owner-notification-settings")


class NotificationsPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    quiet_start_utc_minute: StrictInt | None
    quiet_end_utc_minute: StrictInt | None
    owner_utc_offset_minutes: StrictInt
    digest_enabled: StrictBool


@router.get("/api/settings/notifications")
async def get_notifications(request: Request, auth: AuthContext = Depends(authenticate)):
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        result = await owner_settings.get_notifications(session)
    return {"schema_version": "0.2", "data": result.as_dict()}


@router.patch("/api/settings/notifications")
async def patch_notifications(request: Request, auth: AuthContext = Depends(authenticate)):
    owner_id = owner_of(auth)
    envelope = await read_envelope(request)
    expected_revision = rev_to_int(require_revision(envelope))
    payload = parse_payload(NotificationsPayload, envelope)

    async def handler(session) -> Outcome:
        result = await owner_settings.set_notifications(
            session,
            quiet_start_utc_minute=payload.quiet_start_utc_minute,
            quiet_end_utc_minute=payload.quiet_end_utc_minute,
            owner_utc_offset_minutes=payload.owner_utc_offset_minutes,
            digest_enabled=payload.digest_enabled,
            expected_revision=expected_revision,
            actor_id=owner_id,
        )
        return Outcome(entity_type="system", entity_id=_ENTITY_ID, revision=result.revision, result=result.as_dict())

    return await execute(
        request,
        auth=auth,
        command_kind="owner.notifications.set",
        target_scope="owner:settings:notifications",
        target_id=_ENTITY_ID,
        envelope=envelope,
        payload=payload,
        handler=handler,
    )
