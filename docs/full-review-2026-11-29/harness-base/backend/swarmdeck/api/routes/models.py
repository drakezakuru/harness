"""Маршруты шлюза к моделям (поверхность агента): chat completions, Messages (Anthropic) и список моделей."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

from swarmdeck.api.app import authenticate_agent
from swarmdeck.api.auth import AuthContext, bearer_token
from swarmdeck.api.commanding import read_body
from swarmdeck.gateway import anthropic
from swarmdeck.gateway.chat import MAX_BODY_BYTES
from swarmdeck.gateway.relay import Gateway, JsonResult
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

router = APIRouter()


def _gateway(request: Request) -> Gateway:
    gateway = request.app.state.gateway
    if gateway is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    return gateway


def _idempotency_key(request: Request) -> uuid.UUID:
    """Идемпотентность платного вызова: обязательный UUID в `Idempotency-Key` (без него повтор бы платил дважды)."""
    raw = request.headers.get("idempotency-key", "")
    try:
        key = uuid.UUID(raw)
    except ValueError:
        key = None
    if key is None or str(key) != raw.lower():
        raise SwarmError(
            ErrorCode.validation_error,
            field_errors=[FieldError(field="Idempotency-Key", code="uuid_required")],
        )
    return key


@router.post("/v1/chat/completions")
async def chat_completions(
    request: Request, auth: AuthContext = Depends(authenticate_agent)
) -> Response:
    gateway = _gateway(request)
    key = _idempotency_key(request)
    raw = await read_body(request, limit=MAX_BODY_BYTES)
    result = await gateway.chat(
        auth=auth,
        run_token=bearer_token(request),
        raw_body=raw,
        idempotency_key=key,
        correlation_id=request.state.correlation_id,
    )
    if isinstance(result, JsonResult):
        return Response(
            result.body,
            status_code=result.status,
            headers={k: v for k, v in result.headers.items() if k.lower() != "content-type"},
            media_type=result.headers.get("Content-Type", "application/json"),
        )
    return StreamingResponse(
        result.iterator,
        media_type="text/event-stream",
        headers={k: v for k, v in result.headers.items() if k.lower() != "content-type"},
        background=BackgroundTask(result.aclose),  # закрыть вызов и если клиент ушёл, не прочитав ни куска
    )


@router.post("/v1/messages")
async def messages(request: Request, auth: AuthContext = Depends(authenticate_agent)) -> Response:
    """Anthropic-вход: тот же шлюз и учёт, что у chat completions; меняется только форма запроса и ответа."""
    gateway = _gateway(request)
    key = _idempotency_key(request)
    raw = await read_body(request, limit=MAX_BODY_BYTES)
    body, model, _stream = anthropic.to_chat_body(raw)
    result = await gateway.chat(
        auth=auth,
        run_token=bearer_token(request),
        raw_body=body,
        idempotency_key=key,
        correlation_id=request.state.correlation_id,
    )
    passthrough = {k: v for k, v in result.headers.items() if k.lower() not in ("content-type", "content-length")}
    if isinstance(result, JsonResult):
        payload = anthropic.to_message(result.body, model)
        return Response(payload, status_code=result.status, headers=passthrough, media_type="application/json")
    return StreamingResponse(
        anthropic.to_event_stream(result.iterator, model),
        media_type="text/event-stream",
        headers=passthrough,
        background=BackgroundTask(result.aclose),
    )


@router.get("/v1/models")
async def list_models(request: Request, auth: AuthContext = Depends(authenticate_agent)) -> JSONResponse:
    data = await _gateway(request).list_models(auth)
    return JSONResponse({"object": "list", "data": data})
