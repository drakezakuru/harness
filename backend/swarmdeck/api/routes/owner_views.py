"""Владельцу для панели: согласования (C05), журнал сессий (C20), промпты (AGENT-03). Только владелец; изменения — C0-команды."""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StrictStr, ValidationError

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import (
    execute,
    parse_payload,
    read_body,
    read_envelope,
    require_revision,
)
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import approvals, journal, owner_ui_state, prompts
from swarmdeck.services.commands import Outcome
from swarmdeck.wire.c05_approval import ApprovalDecisionPayload, ApprovalStatus, OwnerApproval
from swarmdeck.wire.c20_journal import JournalPageDTO, SessionRunDTO
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.prompts import PromptKind, PromptPointer, PromptVersion
from swarmdeck.wire.types import rev_to_int

router = APIRouter()


class _Env(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"] = "0.2"


class ApprovalList(_Env):
    items: list[OwnerApproval]


class SessionList(_Env):
    items: list[SessionRunDTO]


class PromptHistory(_Env):
    current: PromptPointer
    versions: list[PromptVersion]


class PromptPublishPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    content: StrictStr
    note: StrictStr | None = None


class PromptRollbackPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version_id: StrictStr


class CurrentSessionPayload(BaseModel):
    """Выбор сессии ботом: `null` очищает выбор."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: uuid.UUID | None = None


# ---- выбранная сессия (шаг 2b) ------------------------------------------------------------------------------------


@router.get("/api/owner/current-session")
async def get_current_session(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        session_id = await owner_ui_state.get_current_session(session)
    return JSONResponse({"schema_version": "0.2", "session_id": None if session_id is None else str(session_id)})


@router.put("/api/owner/current-session")
async def put_current_session(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    """Пишет бот при открытии сессии; панель только читает (выбор в localStorage у неё свой)."""
    owner = owner_of(auth)
    raw = await read_body(request)
    try:
        payload = CurrentSessionPayload.model_validate_json(raw)
    except ValidationError:
        raise SwarmError(ErrorCode.validation_error) from None
    async with transaction(sessionmaker_of(request)) as session:
        session_id = await owner_ui_state.set_current_session(session, owner, payload.session_id)
    return JSONResponse({"schema_version": "0.2", "session_id": None if session_id is None else str(session_id)})


# ---- согласования -------------------------------------------------------------------------------------------------


@router.get("/api/approvals", response_model=ApprovalList)
async def list_approvals(
    request: Request, status: ApprovalStatus | None = None, limit: int = 50, auth: AuthContext = Depends(authenticate)
) -> ApprovalList:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return ApprovalList(items=await approvals.list_approvals(session, owner_id=owner, status=status, limit=limit))


@router.get("/api/approvals/{approval_id}")
async def get_approval(approval_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        found = await approvals.get_approval(session, owner_id=owner, approval_id=approval_id)
    return JSONResponse({"schema_version": "0.2", "data": found.model_dump(mode="json")})


@router.post("/api/approvals/{approval_id}/decision")
async def decide_approval(approval_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner = owner_of(auth)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(ApprovalDecisionPayload, envelope)

    async def handler(session) -> Outcome:
        row = await approvals.decide(
            session, owner_id=owner, approval_id=approval_id, expected_revision=rev_to_int(revision), decision=payload.decision
        )
        dtoo = approvals.to_dto(row, await _now(session))
        return Outcome(entity_type="approval", entity_id=approval_id, revision=row.revision, result=dtoo.model_dump(mode="json"))

    return await execute(
        request, auth=auth, command_kind="approval.decide", target_scope=f"approval:{approval_id}", target_id=approval_id,
        envelope=envelope, payload=payload, handler=handler,
    )


async def _now(session):
    from sqlalchemy import func, select

    return (await session.execute(select(func.clock_timestamp()))).scalar_one()


@router.post("/api/approvals/{approval_id}/revoke")
async def revoke_approval(approval_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    from swarmdeck.wire.c02_commands import EmptyPayload

    owner = owner_of(auth)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(EmptyPayload, envelope)

    async def handler(session) -> Outcome:
        row = await approvals.revoke(session, owner_id=owner, approval_id=approval_id, expected_revision=rev_to_int(revision))
        dtoo = approvals.to_dto(row, await _now(session))
        return Outcome(entity_type="approval", entity_id=approval_id, revision=row.revision, result=dtoo.model_dump(mode="json"))

    return await execute(
        request, auth=auth, command_kind="approval.revoke", target_scope=f"approval:{approval_id}", target_id=approval_id,
        envelope=envelope, payload=payload, handler=handler,
    )


# ---- журнал сессий ------------------------------------------------------------------------------------------------


@router.get("/api/sessions", response_model=SessionList)
async def list_sessions(
    request: Request, task_id: uuid.UUID | None = None, incomplete: bool = False, auth: AuthContext = Depends(authenticate)
) -> SessionList:
    owner_of(auth)
    if task_id is None and not incomplete:
        raise SwarmError(ErrorCode.validation_error)
    async with transaction(sessionmaker_of(request)) as session:
        items = (
            await journal.list_incomplete_sessions(session, task_id=task_id)
            if incomplete
            else await journal.list_sessions_by_task(session, task_id)  # type: ignore[arg-type]
        )
    return SessionList(items=items[:200])


@router.get("/api/sessions/{session_id}/entries", response_model=JournalPageDTO)
async def session_entries(
    session_id: uuid.UUID, request: Request, after_seq: int = 0, limit: int = 100, auth: AuthContext = Depends(authenticate)
) -> JournalPageDTO:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return await journal.list_entries(session, session_id, after_seq=after_seq, limit=limit, principal_kind="owner")


# ---- промпты ------------------------------------------------------------------------------------------------------


@router.get("/api/prompts/versions/{version_id}")
async def prompt_version_text(version_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        text = await prompts.version_content(session, version_id)
    return JSONResponse({"schema_version": "0.2", "version_id": str(version_id), "content": text})


@router.get("/api/prompts/{kind}/{name}", response_model=PromptHistory)
async def prompt_history(kind: PromptKind, name: str, request: Request, auth: AuthContext = Depends(authenticate)) -> PromptHistory:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return PromptHistory(
            current=await prompts.current(session, kind=kind, name=name),
            versions=await prompts.history(session, kind=kind, name=name),
        )


@router.post("/api/prompts/{kind}/{name}")
async def publish_prompt(kind: PromptKind, name: str, request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner = owner_of(auth)
    envelope = await read_envelope(request)
    payload = parse_payload(PromptPublishPayload, envelope)

    async def handler(session) -> Outcome:
        pointer = await prompts.publish(
            session, kind=kind, name=name, content=payload.content, author_id=owner, expected_revision=envelope.expected_revision,
            note=payload.note,
        )
        return Outcome(
            entity_type="prompt_bundle", entity_id=uuid.UUID(pointer.pointer_id), revision=rev_to_int(pointer.revision),
            result=pointer.model_dump(mode="json"),
        )

    return await execute(
        request, auth=auth, command_kind="prompt.publish", target_scope=f"prompt:{kind.value}:{name}", target_id=None,
        envelope=envelope, payload=payload, handler=handler, ok_status=201,
    )


@router.post("/api/prompts/{kind}/{name}/rollback")
async def rollback_prompt(kind: PromptKind, name: str, request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner = owner_of(auth)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(PromptRollbackPayload, envelope)

    async def handler(session) -> Outcome:
        pointer = await prompts.rollback(
            session, kind=kind, name=name, version_id=payload.version_id, author_id=owner, expected_revision=revision
        )
        return Outcome(
            entity_type="prompt_bundle", entity_id=uuid.UUID(pointer.pointer_id), revision=rev_to_int(pointer.revision),
            result=pointer.model_dump(mode="json"),
        )

    return await execute(
        request, auth=auth, command_kind="prompt.rollback", target_scope=f"prompt:{kind.value}:{name}", target_id=None,
        envelope=envelope, payload=payload, handler=handler,
    )
