"""Официальные домены сервисов: список владельца (чтение и команда добавить/убрать)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, StrictBool, StrictStr

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import execute, read_envelope
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import official_domains
from swarmdeck.services.commands import Outcome

router = APIRouter()


class DomainList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"] = "0.2"
    items: list[str]


class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    domain: StrictStr
    official: StrictBool = True


@router.get("/api/official-domains", response_model=DomainList)
async def list_domains(request: Request, auth: AuthContext = Depends(authenticate)) -> DomainList:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return DomainList(items=await official_domains.list_domains(session))


@router.post("/api/official-domains")
async def set_domain(request: Request, auth: AuthContext = Depends(authenticate)):
    """Команда владельца (C0): `{"domain": "example.com", "official": true|false}`; результат — весь список."""
    owner_of(auth)
    envelope = await read_envelope(request)
    payload = _Payload.model_validate(envelope.payload)

    async def handler(session) -> Outcome:
        items = await official_domains.set_official(session, payload.domain, official=payload.official)
        return Outcome(entity_type="official_domains", entity_id=None, revision=None, result={"items": items})

    return await execute(
        request, auth=auth, command_kind="official_domain.set", target_scope="official_domains", target_id=None,
        envelope=envelope, payload=payload, handler=handler,
    )
