"""Реестр агентов (agent-registry): поверхность владельца для панели «Рой» и служебная — для лаунчеров.

Владелец смотрит список и живой лог, останавливает агента и вносит правку (steer).
Лаунчеры (roy bash-скрипт по Unix-сокету службы `roy`, бэкенд — прямым вызовом сервиса)
регистрируют запуск и шлют пульс. Заголовкам клиента личность не доверяется: службу
определяет сокет (`api/service_channel.py`).
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from swarmdeck.api.app import authenticate, authenticate_service, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import command_response, read_body, read_envelope
from swarmdeck.api.routes.host import service_of
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import agent_registry, registry_directives
from swarmdeck.wire.errors import ErrorCode, SwarmError

router = APIRouter()

ROY_WRITERS = frozenset({"roy"})  # служба-лаунчер bash-роя (сокет roy.sock, 0600)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Register(_Strict):
    name: str = Field(max_length=agent_registry.MAX_NAME * 2)
    role: str = Field(max_length=agent_registry.MAX_ROLE * 2)
    goal: str = Field(default="", max_length=agent_registry.MAX_GOAL)
    launch_method: str
    task_id: uuid.UUID | None = None
    node_id: str | None = Field(default=None, max_length=agent_registry.MAX_NODE * 2)
    log_path: str | None = Field(default=None, max_length=1000)
    pid: int | None = None


class _Heartbeat(_Strict):
    agent_id: uuid.UUID
    status: str | None = None


class _Steer(_Strict):
    text: str = Field(max_length=agent_registry.MAX_STEER)


async def _body[M: BaseModel](request: Request, model: type[M]) -> M:
    try:
        return model.model_validate_json(await read_body(request))
    except ValidationError:
        raise SwarmError(ErrorCode.validation_error) from None


# ---- поверхность владельца (панель «Рой») --------------------------------------------------------------------


@router.get("/api/agent-registry")
async def list_registry(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return {"schema_version": "0.2", "items": await agent_registry.list_agents(s)}


@router.get("/api/agent-registry/{agent_id}/log")
async def log_tail(
    request: Request, agent_id: uuid.UUID, lines: int = 200, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return {"schema_version": "0.2", **await agent_registry.get_log_tail(s, agent_id, max_lines=lines)}


@router.post("/api/agent-registry/{agent_id}/stop")
async def stop_agent(request: Request, agent_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return {"schema_version": "0.2", "agent": await agent_registry.stop(s, agent_id)}


@router.post("/api/agent-registry/{agent_id}/steer")
async def steer_agent(request: Request, agent_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    body = await _body(request, _Steer)
    async with transaction(sessionmaker_of(request)) as s:
        return {"schema_version": "0.2", **await agent_registry.steer(s, agent_id, body.text)}


@router.get("/api/agent-registry/{agent_id}/directive")
async def directive_capability(request: Request, agent_id: uuid.UUID, auth: AuthContext = Depends(authenticate)):
    async with transaction(sessionmaker_of(request)) as s:
        return {"schema_version": "0.2", **await registry_directives.capability(
            s, owner_id=owner_of(auth), agent_id=agent_id)}


@router.post("/api/agent-registry/{agent_id}/directive")
async def directive_submit(request: Request, agent_id: uuid.UUID, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    envelope = await read_envelope(request)
    if envelope.expected_revision is not None:
        raise SwarmError(ErrorCode.validation_error)
    async with transaction(sessionmaker_of(request)) as s:
        result = await registry_directives.dispatch(s, owner_id=owner, agent_id=agent_id,
            command_id=uuid.UUID(envelope.command_id), payload=envelope.payload)
    return command_response(result, 200)


@router.get("/api/agent-registry/{agent_id}/directive/{command_id}")
async def directive_status(request: Request, agent_id: uuid.UUID, command_id: uuid.UUID,
                           auth: AuthContext = Depends(authenticate)):
    async with transaction(sessionmaker_of(request)) as s:
        return {"schema_version": "0.2", **await registry_directives.status(
            s, owner_id=owner_of(auth), agent_id=agent_id, command_id=command_id)}


# ---- служебная поверхность (лаунчер роя по Unix-сокету) -------------------------------------------------------


@router.post("/internal/agent-registry/register")
async def internal_register(request: Request, auth: AuthContext = Depends(authenticate_service)) -> dict[str, Any]:
    service_of(auth, ROY_WRITERS)
    body = await _body(request, _Register)
    async with transaction(sessionmaker_of(request)) as s:
        view = await agent_registry.register(s, **body.model_dump())
    return {"schema_version": "0.2", "agent": view}


@router.post("/internal/agent-registry/heartbeat")
async def internal_heartbeat(request: Request, auth: AuthContext = Depends(authenticate_service)) -> dict[str, Any]:
    service_of(auth, ROY_WRITERS)
    body = await _body(request, _Heartbeat)
    async with transaction(sessionmaker_of(request)) as s:
        view = await agent_registry.heartbeat(s, body.agent_id, status=body.status)
    return {"schema_version": "0.2", "agent": view}


# Лаунчер знает имя папки агента, но не agent_id: поиск по имени и действия по найденному pid.


@router.get("/internal/agent-registry/lookup")
async def internal_lookup(
    request: Request, name: str, auth: AuthContext = Depends(authenticate_service)
) -> dict[str, Any]:
    service_of(auth, ROY_WRITERS)
    async with transaction(sessionmaker_of(request)) as s:
        return {"schema_version": "0.2", "agent": await agent_registry.latest_by_name(s, name)}


@router.get("/internal/agent-registry/{agent_id}")
async def internal_get(
    request: Request, agent_id: uuid.UUID, auth: AuthContext = Depends(authenticate_service)
) -> dict[str, Any]:
    service_of(auth, ROY_WRITERS)
    async with transaction(sessionmaker_of(request)) as s:
        return {"schema_version": "0.2", "agent": await agent_registry.get_entry(s, agent_id)}


@router.post("/internal/agent-registry/{agent_id}/stop")
async def internal_stop(
    request: Request, agent_id: uuid.UUID, auth: AuthContext = Depends(authenticate_service)
) -> dict[str, Any]:
    service_of(auth, ROY_WRITERS)
    async with transaction(sessionmaker_of(request)) as s:
        return {"schema_version": "0.2", "agent": await agent_registry.stop(s, agent_id)}


@router.post("/internal/agent-registry/{agent_id}/steer")
async def internal_steer(
    request: Request, agent_id: uuid.UUID, auth: AuthContext = Depends(authenticate_service)
) -> dict[str, Any]:
    service_of(auth, ROY_WRITERS)
    body = await _body(request, _Steer)
    async with transaction(sessionmaker_of(request)) as s:
        return {"schema_version": "0.2", **await agent_registry.steer(s, agent_id, body.text)}
