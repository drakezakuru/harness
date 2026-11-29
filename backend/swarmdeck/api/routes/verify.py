"""Ручная сверка моделей (C11) для владельца: только по команде; запрос выполняется в фоне ровно один раз, итог читается опросом."""

from __future__ import annotations

import asyncio
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import execute, read_envelope
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.gateway.db_sources import DbSources
from swarmdeck.services import verification
from swarmdeck.services.commands import Outcome
from swarmdeck.wire.c11_verification import VerificationRequest
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import rev_to_int

MAX_ACTIVE_RUNS = 4
router = APIRouter()


class _Env(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"] = "0.2"


class RequestList(_Env):
    items: list[VerificationRequest]


class RequestEnvelope(_Env):
    data: VerificationRequest


class _Free(BaseModel):
    model_config = ConfigDict(extra="allow")


@router.get("/api/verify/requests", response_model=RequestList)
async def list_requests(request: Request, auth: AuthContext = Depends(authenticate)) -> RequestList:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return RequestList(items=await verification.list_requests(session))


@router.get("/api/verify/requests/{request_id}", response_model=RequestEnvelope)
async def get_request(request_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)) -> RequestEnvelope:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return RequestEnvelope(data=await verification.get_request(session, request_id))


@router.post("/api/verify/run")
async def run_verification(request: Request, auth: AuthContext = Depends(authenticate)):
    """Единственный вход в сверку: команда владельца (C0). Возвращает запрос в состоянии `queued`; итоговый отчёт — позже."""
    owner = owner_of(auth)
    gateway = request.app.state.gateway
    if gateway is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    state = request.app.state.__dict__
    background = state.setdefault("verification_tasks", set())
    if state.get("verification_slots", 0) >= MAX_ACTIVE_RUNS or state.get("verification_closing", False):
        raise SwarmError(ErrorCode.rate_limited, "Идёт несколько сверок: дождитесь их завершения.")
    state["verification_slots"] = state.get("verification_slots", 0) + 1  # слот занят до первого await: параллельные запросы не обходят лимит
    try:
        return await _run(request, auth, owner, gateway, background)
    except BaseException:
        state["verification_slots"] -= 1
        raise


async def _run(request: Request, auth: AuthContext, owner: uuid.UUID, gateway, background: set) -> object:
    state = request.app.state.__dict__
    envelope = await read_envelope(request)
    payload = _Free.model_validate(envelope.payload)
    sessionmaker = sessionmaker_of(request)
    created: list[VerificationRequest] = []

    async def handler(session) -> Outcome:
        item = await verification.create_request(
            session, DbSources(sessionmaker), owner_id=owner, command_id=uuid.UUID(envelope.command_id), payload=envelope.payload
        )
        created.append(item)
        return Outcome(entity_type="verification_request", entity_id=uuid.UUID(item.request_id), revision=rev_to_int(item.revision), result=item.model_dump(mode="json"))

    response = await execute(
        request, auth=auth, command_kind="verify.run", target_scope="verify:new", target_id=None,
        envelope=envelope, payload=payload, handler=handler, ok_status=201,
    )
    if created and response.status_code == 201:
        # выполнение после фиксации команды; повторный запуск того же запроса безопасен: захват `queued → running` атомарен
        task = asyncio.create_task(verification.execute_request(gateway, sessionmaker, uuid.UUID(created[0].request_id)))
        background.add(task)

        def done(finished: asyncio.Task) -> None:
            background.discard(finished)
            state["verification_slots"] -= 1

        task.add_done_callback(done)
    else:
        state["verification_slots"] -= 1
    return response
