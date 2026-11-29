"""Откат владельцем (C21): точки возврата, команда отката одной кнопкой, честная квитанция (`partial`/`skipped_domains`).

Откат не отменяет внешние эффекты и не трогает работу владельца (→ п. B27): незатронутое перечисляется в квитанции, а не
скрывается. Для точек `release`/`system` нужно согласие C05 `revert` (`approval_id` в теле команды)."""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import (
    execute,
    parse_payload,
    read_envelope,
    require_create,
    require_revision,
)
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.core.models.journal import RollbackPoint
from swarmdeck.services import approvals, rollback, rollback_domains, session_modes
from swarmdeck.services.commands import Outcome
from swarmdeck.wire.c21_rollback import RevertReceiptDTO, RollbackCaptureDTO, RollbackPointDTO
from swarmdeck.wire.errors import ErrorCode, SwarmError

router = APIRouter()


class PointList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"] = "0.2"
    items: list[RollbackPointDTO]


class ReceiptEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"] = "0.2"
    data: RevertReceiptDTO


class RevertPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    rollback_point_id: uuid.UUID
    mode: Literal["safe", "full"] = "safe"
    approval_id: uuid.UUID | None = None
    # Владелец нажал кнопку в диалоге: для release/system это и есть одно подтверждение (O09); согласие C05 пишется само.
    confirmed: bool = False


class CapturePayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    reason: str = Field(min_length=1, max_length=500)
    domains: list[Literal["prompts", "config"]] = Field(min_length=1, max_length=2)


@router.post("/api/rollback/points")
async def capture(request: Request, auth: AuthContext = Depends(authenticate)):
    """Точка возврата по просьбе владельца: версии промптов и/или список официальных доменов (`system`-область).
    Откат такой точки требует согласия `revert`; `command_id` делает повтор безопасным."""
    owner_of(auth)
    envelope = await read_envelope(request)
    require_create(envelope)
    payload = parse_payload(CapturePayload, envelope)
    if len(set(payload.domains)) != len(payload.domains):
        raise SwarmError(ErrorCode.validation_error)

    async def handler(session) -> Outcome:
        epoch = await session.scalar(text("SELECT restore_epoch FROM system_control"))
        point = await rollback.capture_rollback_point(
            session,
            RollbackCaptureDTO(
                scope="system", reason=payload.reason, trigger="manual", consistency_epoch=str(epoch),
                expected_revision="0", domains=list(payload.domains),
            ),
            handlers=rollback_domains.process_handlers(),
        )
        return Outcome(
            entity_type="rollback_point", entity_id=uuid.UUID(point.rollback_point_id), revision=1,
            result=point.model_dump(mode="json"),
        )

    return await execute(
        request, auth=auth, command_kind="rollback.capture", target_scope="rollback_point:new", target_id=None,
        envelope=envelope, payload=payload, handler=handler, ok_status=201,
    )


@router.get("/api/rollback/points", response_model=PointList)
async def list_points(
    request: Request, task_id: uuid.UUID | None = None, limit: int = 50, auth: AuthContext = Depends(authenticate)
) -> PointList:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return PointList(items=await rollback.list_rollback_points(session, task_id=task_id, limit=limit))


@router.get("/api/rollback/points/{rollback_point_id}/preview")
async def preview_point(
    rollback_point_id: uuid.UUID,
    request: Request,
    expected_revision: str | None = None,
    auth: AuthContext = Depends(authenticate),
):
    """Owner-only, read-only preview; unlike revert this does not consume approvals or points."""
    owner_of(auth)
    if not expected_revision:  # после проверки владельца: чужой вызов получает отказ доступа, а не 422
        raise SwarmError(ErrorCode.validation_error)
    async with transaction(sessionmaker_of(request)) as session:
        result = await rollback.preview_rollback_point(
            session,
            rollback_point_id=rollback_point_id,
            expected_revision=expected_revision,
            handlers=rollback_domains.process_handlers(),
        )
    return {"schema_version": "0.2", "data": result}


@router.get("/api/rollback/reverts/{revert_id}", response_model=ReceiptEnvelope)
async def get_revert(revert_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)) -> ReceiptEnvelope:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        receipt = await rollback.get_revert_receipt(session, revert_id)
    if receipt is None:
        raise SwarmError(ErrorCode.not_found)
    return ReceiptEnvelope(data=receipt)


@router.post("/api/rollback/revert")
async def revert(request: Request, auth: AuthContext = Depends(authenticate)):
    """Команда отката: `command_id` — это `revert_id` (повтор той же команды возвращает ту же квитанцию), `expected_revision` —
    ревизия цели из точки (`expected_revision` в `RollbackPointDTO`)."""
    owner = owner_of(auth)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(RevertPayload, envelope)
    revert_id = uuid.UUID(envelope.command_id)
    # L1-3C: откат — разрушительное действие. Режим сессии решает до эффекта; согласие привязано
    # к отпечатку (точка + режим + command_id), поэтому одобренная другая запись не подойдёт.
    await session_modes.guard(
        request,
        session_modes.Action(
            kind="rollback.revert",
            target=str(payload.rollback_point_id),
            description=f"Откат точки возврата {payload.rollback_point_id} в режиме {payload.mode}",
            params={
                "rollback_point_id": str(payload.rollback_point_id),
                "mode": payload.mode,
                "command_id": envelope.command_id,
            },
        ),
    )

    async def handler(session) -> Outcome:
        approval_id = payload.approval_id
        if approval_id is None and payload.confirmed:
            point = await session.get(RollbackPoint, payload.rollback_point_id)
            if point is not None and point.scope in {"release", "system"}:
                target = rollback.revert_approval_target(revert_id, payload.rollback_point_id, revision, mode=payload.mode)
                approval_id = (await approvals.create_approval(session, owner_id=owner, target=target, approved=True)).approval_id
        receipt = await rollback.revert_rollback_point(
            session, revert_id=revert_id, rollback_point_id=payload.rollback_point_id, expected_revision=revision,
            owner_id=owner, approval_id=approval_id, mode=payload.mode, handlers=rollback_domains.process_handlers(),
        )
        return Outcome(entity_type="rollback_point", entity_id=payload.rollback_point_id, revision=1, result=receipt.model_dump(mode="json"))

    return await execute(
        request, auth=auth, command_kind="rollback.revert", target_scope=f"rollback_point:{payload.rollback_point_id}",
        target_id=payload.rollback_point_id, envelope=envelope, payload=payload, handler=handler,
    )
