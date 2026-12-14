"""Лимиты агента в панели: шаги цикла и предел ответа модели (CAS по ревизии, аудит)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, StrictInt, model_serializer

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import execute, parse_payload, read_envelope, require_revision
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import agent_limits
from swarmdeck.services.commands import Outcome
from swarmdeck.wire.types import rev_to_int

router = APIRouter()


class LimitsPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    max_steps: StrictInt | None
    max_tokens: StrictInt | None = None

    @model_serializer(mode="wrap")
    def _serialize_patch(self, handler):
        result = handler(self)
        if "max_tokens" not in self.model_fields_set:
            result.pop("max_tokens", None)
        return result


def _env(request: Request) -> tuple[int, int]:
    return (
        getattr(request.app.state, "agent_env_max_steps", 400),
        getattr(request.app.state, "agent_env_max_tokens", 8192),
    )


@router.get("/api/settings/agent-limits")
async def get_agent_limits(request: Request, auth: AuthContext = Depends(authenticate)):
    owner_of(auth)
    steps, tokens = _env(request)
    async with transaction(sessionmaker_of(request)) as session:
        limits = await agent_limits.get_limits(session)
    return agent_limits.as_dict(limits, env_steps=steps, env_tokens=tokens)


@router.patch("/api/settings/agent-limits")
async def patch_agent_limits(request: Request, auth: AuthContext = Depends(authenticate)):
    owner_id = owner_of(auth)
    envelope = await read_envelope(request)
    expected = rev_to_int(require_revision(envelope))
    payload = parse_payload(LimitsPayload, envelope)
    steps, tokens = _env(request)

    async def handler(session) -> Outcome:
        legacy_tokens = (payload.max_tokens if "max_tokens" in payload.model_fields_set
                         else (await agent_limits.get_limits(session)).max_tokens)
        limits = await agent_limits.set_limits(
            session, max_steps=payload.max_steps, max_tokens=legacy_tokens, expected_revision=expected,
            actor_id=owner_id, correlation_id=uuid.UUID(request.state.correlation_id),
        )
        return Outcome(
            entity_type="system", entity_id=agent_limits.ENTITY_ID, revision=limits.revision,
            result=agent_limits.as_dict(limits, env_steps=steps, env_tokens=tokens),
        )

    return await execute(
        request, auth=auth, command_kind="owner.agent_limits.set", target_scope="owner:settings:agent-limits",
        target_id=agent_limits.ENTITY_ID, envelope=envelope, payload=payload, handler=handler,
    )
