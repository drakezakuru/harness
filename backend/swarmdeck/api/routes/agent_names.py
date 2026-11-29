"""Owner API for listing and renaming agent display names."""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import execute, parse_payload, read_envelope, require_revision
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import AgentName
from swarmdeck.services import agent_names
from swarmdeck.services.commands import Outcome
from swarmdeck.wire.types import rev_to_int

router = APIRouter()


class AgentNameList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"] = "0.2"
    items: list[dict[str, object]]


class RenamePayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str


@router.get("/api/agent-names", response_model=AgentNameList)
async def list_agent_names(request: Request, auth: AuthContext = Depends(authenticate)) -> AgentNameList:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        rows = (await session.scalars(select(AgentName).order_by(AgentName.assigned_at, AgentName.id))).all()
    return AgentNameList(items=[agent_names.as_dict(row) for row in rows])


@router.patch("/api/agent-names/{name_id}")
async def rename_agent_name(name_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    owner_id = owner_of(auth)
    envelope = await read_envelope(request)
    expected_revision = rev_to_int(require_revision(envelope))
    payload = parse_payload(RenamePayload, envelope)

    async def handler(session) -> Outcome:
        row = await agent_names.rename(
            session,
            name_id,
            payload.name,
            expected_revision=expected_revision,
            actor_id=owner_id,
        )
        return Outcome(entity_type="agent_name", entity_id=row.id, revision=row.revision, result=agent_names.as_dict(row))

    return await execute(
        request,
        auth=auth,
        command_kind="owner.agent_name.rename",
        target_scope="owner:agent-names",
        target_id=name_id,
        envelope=envelope,
        payload=payload,
        handler=handler,
    )
