"""Переключатели возможностей (поиск, браузер, песочницы) и перезапуск службы для их применения."""

from __future__ import annotations

import json
import uuid

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, StrictBool, StrictStr

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import execute, parse_payload, read_envelope, require_revision
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import feature_switches, session_modes
from swarmdeck.services.commands import Outcome
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import rev_to_int

router = APIRouter()
_RESTART_ID = uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/service-restart")


class FeaturesPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    disabled: list[StrictStr]


class RestartPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    confirm: StrictBool


def _view(request: Request, switches: feature_switches.FeatureSwitches) -> dict:
    state = request.app.state
    return switches.as_dict(
        configured=dict(getattr(state, "features_configured", {})), running=dict(getattr(state, "features_running", {}))
    )


@router.get("/api/settings/features")
async def get_features(request: Request, auth: AuthContext = Depends(authenticate)):
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        switches = await feature_switches.get_feature_switches(session)
    return _view(request, switches)


@router.patch("/api/settings/features")
async def patch_features(request: Request, auth: AuthContext = Depends(authenticate)):
    owner_id = owner_of(auth)
    envelope = await read_envelope(request)
    expected_revision = rev_to_int(require_revision(envelope))
    payload = parse_payload(FeaturesPayload, envelope)

    async def handler(session) -> Outcome:
        switches = await feature_switches.set_feature_switches(
            session, list(payload.disabled), expected_revision=expected_revision, actor_id=owner_id,
            correlation_id=uuid.UUID(request.state.correlation_id),
        )
        return Outcome(entity_type="system", entity_id=feature_switches.ENTITY_ID, revision=switches.revision, result=_view(request, switches))

    return await execute(
        request, auth=auth, command_kind="owner.features.set", target_scope="owner:settings:features",
        target_id=feature_switches.ENTITY_ID, envelope=envelope, payload=payload, handler=handler,
    )


@router.post("/api/system/restart")
async def restart_service(request: Request, auth: AuthContext = Depends(authenticate)):
    """Плавный перезапуск службы (запуски агентов возвращаются в очередь, К13). Только с явным подтверждением."""
    owner_of(auth)
    envelope = await read_envelope(request)
    payload = parse_payload(RestartPayload, envelope)
    if not payload.confirm:
        raise SwarmError(ErrorCode.validation_error)
    # L1-3C: перезапуск службы — разрушительное действие; гейт до эффекта и до проверки hook.
    await session_modes.guard(
        request,
        session_modes.Action(
            kind="system.restart",
            target=str(_RESTART_ID),
            description="Плавный перезапуск службы swarmdeck",
            params={"command_id": envelope.command_id, "confirm": True},
        ),
    )
    hook = getattr(request.app.state, "request_restart", None)
    if hook is None:
        raise SwarmError(ErrorCode.dependency_unavailable)

    async def handler(session) -> Outcome:
        return Outcome(entity_type="system", entity_id=_RESTART_ID, revision=None, result={"restarting": True})

    response = await execute(
        request, auth=auth, command_kind="system.restart", target_scope="system:restart", target_id=_RESTART_ID,
        envelope=envelope, payload=payload, handler=handler,
    )
    if response.status_code < 300 and not json.loads(response.body).get("replayed"):
        hook()  # ответ уже сформирован; выход — после него
    return response
