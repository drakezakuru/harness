"""Маршруты СТОП (C15): снимок системы, СТОП ВСЁ, снятие СТОП и подтверждения участников."""

from __future__ import annotations

import asyncio
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text

from swarmdeck.api.app import authenticate, authenticate_service, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import execute, parse_payload, read_envelope, require_revision
from swarmdeck.api.routes import session_modes
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import session_modes as sessions
from swarmdeck.services import stop
from swarmdeck.services.commands import Outcome
from swarmdeck.wire.c15_system import (
    AckPayload,
    RestoreResumePayload,
    ResumePayload,
    StopPayload,
    SystemSnapshot,
)
from swarmdeck.wire.enums import CommandStatus
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError
from swarmdeck.wire.types import rev_to_int

router = APIRouter()
router.include_router(session_modes.router)


class SystemEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"] = "0.2"
    data: SystemSnapshot


@router.get("/healthz")
async def healthz(request: Request) -> JSONResponse:
    """Живость для обратного прокси и мониторинга: без входа, без подробностей. 200 — процесс отвечает и база доступна.
    Пул малых агентов (L10), если подключён, добавляет свои метрики: running/queued/rejected, ожидание, RAM."""
    try:
        async with asyncio.timeout(2):
            async with transaction(sessionmaker_of(request)) as session:
                await session.execute(text("SELECT 1"))
    except Exception:  # noqa: BLE001 — любая причина наружу не выдаётся: ответ один и тот же
        return JSONResponse({"status": "unavailable"}, status_code=503, headers={"Cache-Control": "no-store"})
    body: dict = {"status": "ok"}
    pool = getattr(request.app.state, "small_pool", None)
    if pool is not None:
        body["small_pool"] = pool.metrics()
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


@router.get("/api/system", response_model=SystemEnvelope)
async def get_system(request: Request, auth: AuthContext = Depends(authenticate)) -> SystemEnvelope:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return SystemEnvelope(data=await stop.get_system_snapshot(session))


@router.post("/api/system/stop")
async def stop_all(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    """СТОП ВСЁ. `expected_revision` не требуется: остановка идемпотентна и не должна упираться в устаревший вид."""
    owner_of(auth)
    envelope = await read_envelope(request)
    payload = parse_payload(StopPayload, envelope)
    # L1-3C: режим сессии проверяется до эффекта; в observe — запрет, в confirm — согласие.
    await sessions.guard(
        request,
        sessions.Action(
            kind="system.stop",
            target="system",
            description="СТОП ВСЁ: остановить все процессы роя",
            params={"command_id": envelope.command_id},
        ),
    )

    async def handler(session) -> Outcome:
        barrier, _created = await stop.request_stop(session)
        return Outcome(
            status=CommandStatus.accepted,  # намерение принято устойчиво; «остановлено» скажут участники
            entity_type="stop_barrier",
            entity_id=uuid.UUID(barrier.barrier_id),
            revision=rev_to_int(barrier.revision),
            result=barrier.model_dump(mode="json"),
        )

    response = await execute(
        request, auth=auth, command_kind="system.stop", target_scope="system", target_id=None,
        envelope=envelope, payload=payload, handler=handler,
    )
    participant = request.app.state.gateway_stop
    if participant is not None:
        participant.poke()  # барьер уже зафиксирован: шлюз закрывает вызовы сразу, а не по следующему опросу
    return response


@router.post("/api/system/resume")
async def resume_system(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner_of(auth)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(ResumePayload, envelope)

    async def handler(session) -> Outcome:
        snapshot = await stop.resume(
            session, barrier_id=uuid.UUID(payload.barrier_id), expected_revision=revision
        )
        return Outcome(
            entity_type="system",
            entity_id=uuid.UUID(snapshot.system_id),
            revision=rev_to_int(snapshot.revision),
            result=snapshot.model_dump(mode="json"),
        )

    return await execute(
        request, auth=auth, command_kind="system.resume", target_scope="system", target_id=None,
        envelope=envelope, payload=payload, handler=handler,
    )


@router.post("/api/system/restore/resume")
async def resume_restore(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    """Снять карантин после восстановления из копии: отдельное решение владельца (не то же, что снятие СТОП)."""
    owner_of(auth)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(RestoreResumePayload, envelope)
    # L1-3C: снятие карантина после восстановления — разрушительное решение владельца, гейт действует.
    await sessions.guard(
        request,
        sessions.Action(
            kind="system.restore.resume",
            target=str(payload.restore_id),
            description="Снять карантин после восстановления из копии",
            params={"restore_id": str(payload.restore_id), "expected_revision": revision},
        ),
    )

    async def handler(session) -> Outcome:
        snapshot = await stop.resume_restore(session, restore_id=uuid.UUID(payload.restore_id), expected_revision=revision)
        return Outcome(
            entity_type="system", entity_id=uuid.UUID(snapshot.system_id), revision=rev_to_int(snapshot.revision),
            result=snapshot.model_dump(mode="json"),
        )

    return await execute(
        request, auth=auth, command_kind="system.restore_resume", target_scope="system", target_id=None,
        envelope=envelope, payload=payload, handler=handler,
    )


@router.post("/internal/system/stop-ack")
async def stop_ack(request: Request, auth: AuthContext = Depends(authenticate_service)) -> JSONResponse:
    """Подтверждение участника СТОП (gateway, sandbox_actuator, …): личность — из канала, не из тела."""
    participant = auth.service_kind
    if participant is None:
        raise SwarmError(ErrorCode.forbidden)
    envelope = await read_envelope(request)
    if envelope.expected_revision is not None:
        raise SwarmError(
            ErrorCode.validation_error,
            field_errors=[FieldError(field="expected_revision", code="revision_rule")],
        )
    payload = parse_payload(AckPayload, envelope)

    async def handler(session) -> Outcome:
        barrier = await stop.acknowledge(
            session,
            participant=participant,
            barrier_id=uuid.UUID(payload.barrier_id),
            stop_epoch=rev_to_int(payload.stop_epoch),
            state=payload.state,
            pending_refs=[uuid.UUID(r) for r in payload.pending_refs],
        )
        return Outcome(
            entity_type="stop_barrier",
            entity_id=uuid.UUID(barrier.barrier_id),
            revision=rev_to_int(barrier.revision),
            result=barrier.model_dump(mode="json"),
        )

    return await execute(
        request, auth=auth, command_kind="system.stop_ack", target_scope=f"participant:{participant}",
        target_id=None, envelope=envelope, payload=payload, handler=handler,
    )
