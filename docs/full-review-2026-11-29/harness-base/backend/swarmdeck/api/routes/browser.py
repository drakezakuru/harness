"""HTTP-маршруты C13: scoped browser broker и владелец handoff."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from swarmdeck.api.app import authenticate, identify_agent
from swarmdeck.api.auth import AuthContext, bearer_token
from swarmdeck.api.commanding import parse_payload, read_envelope, require_create, require_revision
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.services.browser import BrowserService
from swarmdeck.wire.c13_browser import HandoffRequest, HandoffReturn, SessionOpen, SessionOperation
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import text_max

router = APIRouter()


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class HandoffPayload(_Strict):
    owner_note: text_max(512) | None = None  # type: ignore[valid-type]


class EmptyPayload(_Strict):
    pass


def _service(request: Request) -> BrowserService:
    service = request.app.state.browser
    if service is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    return service


def _body(status: str, data: Any) -> JSONResponse:
    if hasattr(data, "model_dump"):
        data = data.model_dump(mode="json")
    return JSONResponse({"schema_version": "0.2", "status": status, "result": data})


@router.post("/browser/sessions")
async def open_session(request: Request, auth: AuthContext = Depends(identify_agent)) -> JSONResponse:
    service = _service(request)
    envelope = await read_envelope(request)
    require_create(envelope)
    payload = parse_payload(SessionOpen, envelope)
    lease = await service.open_session(
        auth=auth,
        run_token=bearer_token(request),
        command_id=uuid.UUID(envelope.command_id),
        request=payload,
    )
    return _body("completed", lease)


@router.post("/browser/sessions/{session_id}/operations")
async def operate(
    session_id: uuid.UUID, request: Request, auth: AuthContext = Depends(identify_agent)
) -> JSONResponse:
    service = _service(request)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(SessionOperation, envelope)
    result = await service.operate(
        auth=auth,
        run_token=bearer_token(request),
        session_id=session_id,
        command_id=uuid.UUID(envelope.command_id),
        expected_revision=revision,
        operation=payload,
    )
    return _body("completed", result)


@router.get("/browser/sessions/{session_id}")
async def status(
    session_id: uuid.UUID, request: Request, auth: AuthContext = Depends(identify_agent)
) -> JSONResponse:
    del auth
    result = await _service(request).get_status(run_token=bearer_token(request), session_id=session_id)
    return _body("completed", result)


@router.post("/api/browser/sessions/{session_id}/handoff")
async def handoff(
    session_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)
) -> JSONResponse:
    owner_of(auth)  # принципал проверяется раньше, чем состояние зависимостей
    service = _service(request)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(HandoffPayload, envelope)
    result = await service.request_handoff(
        auth=auth,
        session_id=session_id,
        request=HandoffRequest(expected_revision=revision, owner_note=payload.owner_note),
    )
    return _body("completed", result)


@router.post("/api/browser/sessions/{session_id}/handoff/return")
async def handoff_return(
    session_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)
) -> JSONResponse:
    owner_of(auth)
    service = _service(request)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    parse_payload(EmptyPayload, envelope)
    result = await service.return_from_handoff(
        auth=auth,
        session_id=session_id,
        request=HandoffReturn(expected_revision=revision),
    )
    return _body("completed", result)
