"""Лимиты агента в панели: шаги цикла и предел ответа модели (CAS по ревизии, аудит)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, StrictInt

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import execute, parse_payload, read_body, require_revision
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.gateway.chat import reject_legacy_token_limits
from swarmdeck.services import agent_limits
from swarmdeck.services.commands import Outcome
from swarmdeck.wire.canonical import strict_json_loads
from swarmdeck.wire.envelope import parse_command_envelope
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import rev_to_int

router = APIRouter()


class LimitsPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    max_steps: StrictInt | None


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
    raw = await read_body(request)
    try:
        data = strict_json_loads(raw)
    except ValueError as exc:
        raise SwarmError(ErrorCode.validation_error) from exc
    if not isinstance(data, dict):
        raise SwarmError(ErrorCode.validation_error)
    # Inspect raw input before the envelope/payload schemas can reject a generic alias or drop metadata.
    # Payload paths retain their public names ("max_tokens", not "payload.max_tokens").
    reject_legacy_token_limits(data.get("payload"))
    reject_legacy_token_limits({key: value for key, value in data.items() if key != "payload"})
    envelope = parse_command_envelope(data)
    expected = rev_to_int(require_revision(envelope))
    payload = parse_payload(LimitsPayload, envelope)
    steps, tokens = _env(request)

    async def handler(session) -> Outcome:
        legacy_tokens = (await agent_limits.get_limits(session)).max_tokens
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
