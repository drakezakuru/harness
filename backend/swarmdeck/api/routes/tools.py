"""Инструменты агента (Wire v0.2): `POST /tools/fetch`, `POST /tools/search`. Вход — run-токен с нужной capability."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StrictInt, StrictStr

from swarmdeck.api.app import authenticate_agent
from swarmdeck.api.auth import AuthContext, bearer_token
from swarmdeck.api.commanding import parse_payload, read_envelope, require_create
from swarmdeck.services.tools import ToolService
from swarmdeck.wire.errors import ErrorCode, SwarmError

router = APIRouter()


class FetchPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    url: StrictStr
    max_chars: StrictInt


class SearchPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    query: StrictStr
    language: StrictStr | None
    limit: StrictInt


def _tools(request: Request) -> ToolService:
    tools = request.app.state.tools
    if tools is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    return tools


@router.post("/tools/fetch")
async def fetch(request: Request, auth: AuthContext = Depends(authenticate_agent)) -> JSONResponse:
    service = _tools(request)
    envelope = await read_envelope(request)
    require_create(envelope)
    payload = parse_payload(FetchPayload, envelope)
    result = await service.fetch(
        auth=auth, run_token=bearer_token(request), command_id=uuid.UUID(envelope.command_id),
        url=payload.url, max_chars=payload.max_chars,
    )
    return JSONResponse(result.body())


@router.post("/tools/search")
async def search(request: Request, auth: AuthContext = Depends(authenticate_agent)) -> JSONResponse:
    service = _tools(request)
    envelope = await read_envelope(request)
    require_create(envelope)
    payload = parse_payload(SearchPayload, envelope)
    result = await service.search(
        auth=auth, run_token=bearer_token(request), command_id=uuid.UUID(envelope.command_id),
        query=payload.query, language=payload.language, limit=payload.limit,
    )
    return JSONResponse(result.body())
