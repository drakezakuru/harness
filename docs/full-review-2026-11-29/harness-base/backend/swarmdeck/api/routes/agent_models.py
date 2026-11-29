"""Owner API for selecting agent models by role and importance."""

from __future__ import annotations

import os
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, StrictBool, StrictStr, ValidationError

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import execute, parse_payload, read_envelope, require_revision
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import agent_model_settings
from swarmdeck.services.commands import Outcome
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_validation
from swarmdeck.wire.types import rev_to_int

router = APIRouter()


class ModelSelection(BaseModel):
    """Ячейка роль×важность: `alias` — модель источника; `model_id`+`bridge` — any-model на loopback-мосте; всё пустое — «по умолчанию».

    `reasoning_effort` — режим «мышления» роли (`--variant` у opencode). Поле необязательное:
    старые клиенты его не шлют, и тогда действует дефолт владельца (`high`). Для роли оно
    одно, поэтому в двух строках важности должно совпадать.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: Literal["researcher", "finder", "browser", "coder", "designer", "integrator", "qa-runner", "librarian", "scout", "vault-keeper", "deployer", "backup-keeper", "coder-clean", "harness-keeper", "roy-master", "ramzes-keeper", "sentinel", "gd-writer", "gd-sound", "gd-balancer", "translator", "editor", "channel-analyst", "fixer", "key-validator", "pool-keeper", "acceptance", "documentalist", "contenter", "applier", "finding-researcher", "finding-claimer", "finding-auditor", "action-judge", "decision-auditor"]
    important: StrictBool
    alias: StrictStr | None
    model_id: StrictStr | None = None
    bridge: StrictStr | None = None
    reasoning_effort: Literal["minimal", "medium", "high", "max"] | None = None


class AgentModelsPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    models: list[ModelSelection]


class BridgeCheckPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    bridge: StrictStr
    model_id: StrictStr | None = None


def _defaults() -> tuple[str | None, str | None]:
    base = os.getenv("SWARMDECK_AGENT_MODEL", "").strip() or None
    strong = os.getenv("SWARMDECK_AGENT_MODEL_STRONG", "").strip() or None
    return base, strong


@router.get("/api/settings/models")
async def get_agent_models(request: Request, auth: AuthContext = Depends(authenticate)):
    owner_of(auth)
    base, strong = _defaults()
    async with transaction(sessionmaker_of(request)) as session:
        settings = await agent_model_settings.get_agent_model_settings(
            session, base_default=base, strong_default=strong
        )
    return settings.as_dict()


@router.patch("/api/settings/models")
async def patch_agent_models(request: Request, auth: AuthContext = Depends(authenticate)):
    owner_id = owner_of(auth)
    envelope = await read_envelope(request)
    expected_revision = rev_to_int(require_revision(envelope))
    payload = parse_payload(AgentModelsPayload, envelope)
    base, strong = _defaults()

    async def handler(session) -> Outcome:
        settings = await agent_model_settings.set_agent_model_settings(
            session,
            [selection.model_dump(mode="json") for selection in payload.models],
            expected_revision=expected_revision,
            actor_id=owner_id,
            correlation_id=uuid.UUID(request.state.correlation_id),
            base_default=base,
            strong_default=strong,
        )
        return Outcome(
            entity_type="system",
            entity_id=agent_model_settings.ENTITY_ID,
            revision=settings.revision,
            result=settings.as_dict(),
        )

    return await execute(
        request,
        auth=auth,
        command_kind="owner.agent_models.set",
        target_scope="owner:settings:models",
        target_id=agent_model_settings.ENTITY_ID,
        envelope=envelope,
        payload=payload,
        handler=handler,
    )


@router.post("/api/settings/models/check")
async def check_model_bridge(request: Request, auth: AuthContext = Depends(authenticate)):
    """Проба моста any-model: GET {bridge}/v1/models, таймаут 5 с. Не команда — побочных эффектов нет."""
    owner_of(auth)
    try:
        payload = BridgeCheckPayload.model_validate(await request.json())
    except ValidationError as exc:
        raise error_from_validation(exc) from exc
    except ValueError as exc:
        raise SwarmError(ErrorCode.validation_error, "тело запроса — не JSON") from exc
    result = await agent_model_settings.check_bridge(payload.bridge, payload.model_id)
    return {"schema_version": "0.2", "data": result.as_dict()}
