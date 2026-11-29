"""Маршруты реестра рабочих снимков harness (A2): register, status, verify, activate. Cookie владельца + CSRF.

verify/activate — C0-команды с `expected_revision` статуса операции и пустым payload. Файловую границу
(`WorkspaceStore`) приложение получает в `app.state.harness_workspace_store`; без неё verify/activate
отвечают 503, а register/status работают как раньше. Чтение/публикация файлов идёт вне транзакции БД.
"""

from __future__ import annotations

import asyncio
import uuid

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import (
    execute,
    parse_payload,
    read_body,
    require_create,
    require_revision,
)
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import workspace_revisions
from swarmdeck.services.commands import Outcome, lookup_command
from swarmdeck.services.harness_workspace_store import WorkspaceStore
from swarmdeck.wire.envelope import parse_command_envelope
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.harness_workspace import (
    MAX_REGISTER_BODY_BYTES,
    EmptyPayload,
    RegisterUploadPayload,
    UploadStatusEnvelope,
)

router = APIRouter()


@router.post("/api/harness/uploads")
async def register_upload(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner = owner_of(auth)
    envelope = parse_command_envelope(await read_body(request, MAX_REGISTER_BODY_BYTES))
    require_create(envelope)
    payload = parse_payload(RegisterUploadPayload, envelope)
    command_id = uuid.UUID(envelope.command_id)

    async def handler(session) -> Outcome:
        return await workspace_revisions.register_upload(
            session, owner_id=owner, command_id=command_id, payload=payload
        )

    response = await execute(
        request, auth=auth, command_kind="harness.upload.register", target_scope="owner:harness-uploads",
        target_id=None, envelope=envelope, payload=payload, handler=handler, ok_status=201,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/api/harness/uploads/{upload_id}", response_model=UploadStatusEnvelope)
async def get_upload(
    upload_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)
) -> JSONResponse:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        view = await workspace_revisions.upload_status(session, owner_id=owner, upload_id=upload_id)
    body = UploadStatusEnvelope(data=view)
    return JSONResponse(body.model_dump(mode="json"), headers={"Cache-Control": "no-store"})


def _store(request: Request) -> WorkspaceStore:
    store = getattr(request.app.state, "harness_workspace_store", None)
    if not isinstance(store, WorkspaceStore):
        raise SwarmError(ErrorCode.dependency_unavailable)
    return store


async def _replayed(request: Request, auth: AuthContext, kind: str, scope: str, command_id: uuid.UUID) -> bool:
    """Квитанция уже есть: повтор отдаёт сохранённый ответ и не трогает ни состояние, ни файлы."""
    async with transaction(sessionmaker_of(request)) as session:
        found = await lookup_command(
            session, principal_id=auth.principal_id, command_kind=kind, target_scope=scope, command_id=command_id
        )
    return found is not None


async def _transition(
    request: Request, auth: AuthContext, upload_id: uuid.UUID, kind: str, handler_factory
) -> JSONResponse:
    owner = owner_of(auth)
    envelope = parse_command_envelope(await read_body(request))
    expected = require_revision(envelope)
    payload = parse_payload(EmptyPayload, envelope)
    command_id = uuid.UUID(envelope.command_id)
    scope = f"harness-upload:{upload_id}"
    state: dict = {}

    async def replay_only(session) -> Outcome:  # квитанция уже есть: обработчик не вызывается
        raise SwarmError(ErrorCode.state_conflict)

    handler = replay_only
    if not await _replayed(request, auth, kind, scope, command_id):
        try:
            handler = await handler_factory(_store(request), owner, expected, state)
        except SwarmError:
            # Параллельная та же команда могла завершиться, пока мы ждали: тогда отдаём её квитанцию.
            if not await _replayed(request, auth, kind, scope, command_id):
                raise
    try:
        response = await execute(
            request, auth=auth, command_kind=kind, target_scope=scope, target_id=upload_id, envelope=envelope,
            payload=payload, handler=handler, ok_status=200,
        )
    except BaseException:
        if "undo" in state:
            await asyncio.shield(state["undo"]())
        raise
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/api/harness/uploads/{upload_id}/verify")
async def verify_upload(upload_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    sessionmaker = sessionmaker_of(request)

    async def factory(store: WorkspaceStore, owner: uuid.UUID, expected: str, state: dict):
        plan = await workspace_revisions.plan_verify(
            sessionmaker, owner_id=owner, upload_id=upload_id, expected_revision=expected
        )

        async def undo() -> None:  # сбой после фиксации поколения: verified не выдан, операция снова пригодна
            await workspace_revisions.abort_verify(sessionmaker, plan, "verify_unavailable")

        state["undo"] = undo
        try:
            staged = await asyncio.to_thread(workspace_revisions.read_staging, store, plan)
        except BaseException:
            await asyncio.shield(undo())
            raise

        async def handler(session) -> Outcome:
            return await workspace_revisions.complete_verify(session, store, plan=plan, staged=staged)

        return handler

    return await _transition(request, auth, upload_id, "harness.upload.verify", factory)


@router.post("/api/harness/uploads/{upload_id}/activate")
async def activate_upload(upload_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    sessionmaker = sessionmaker_of(request)

    async def factory(store: WorkspaceStore, owner: uuid.UUID, expected: str, state: dict):
        plan = await workspace_revisions.plan_activate(
            sessionmaker, owner_id=owner, upload_id=upload_id, expected_revision=expected
        )
        if not plan.already_active:
            try:
                await asyncio.to_thread(workspace_revisions.prepare_publish, store, plan)
            except workspace_revisions.PublishRefused as refused:
                if refused.reason == "frozen_changed":
                    await workspace_revisions.demote_unverified(sessionmaker, plan, "frozen_changed")
                raise

        async def handler(session) -> Outcome:
            return await workspace_revisions.complete_activate(session, store, plan=plan)

        return handler

    return await _transition(request, auth, upload_id, "harness.upload.activate", factory)
