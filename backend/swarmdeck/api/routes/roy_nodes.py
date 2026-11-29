"""API узлов мастер-роя: добавление по SSH, подтверждение owner, установка воркера, экспорт.

Подключение — одна строка в `create_app` (см. REPORT.md): `from swarmdeck.api.routes import
roy_nodes as roy_nodes_routes` и `app.include_router(roy_nodes_routes.router)`.
Секреты (`ssh_private_key`, node-token) не попадают ни в ответ, ни в лог: ключ сразу
шифруется, наружу отдаётся только маска и fingerprint.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import read_body
from swarmdeck.api.routes.roy_control import NodeMetrics
from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.core.db import transaction
from swarmdeck.services import roy_nodes
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.wire.errors import ErrorCode, SwarmError

router = APIRouter()


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _NodeAdd(_Strict):
    name: str = Field(max_length=64)
    host: str = Field(max_length=253)
    port: int = 22
    ssh_user: str = Field(default="root", max_length=32)
    api_base: str = Field(default="http://127.0.0.1:8000", max_length=500)
    roles: list[str] = Field(default_factory=lambda: ["swarmdeck"])
    max_agents: int = 0
    ssh_private_key: SecretStr
    ssh_fingerprint: str | None = Field(default=None, max_length=100)


class _Probe(_Strict):
    host: str = Field(max_length=253)
    port: int = 22


class _Install(_Strict):
    confirm_fingerprint: bool = False
    timeout_sec: float = Field(default=180.0, ge=10, le=900)


class _Enabled(_Strict):
    enabled: bool


class _NodeKey(_Strict):
    ssh_private_key: SecretStr
    ssh_fingerprint: str | None = Field(default=None, max_length=100)


class _Import(_Strict):
    schema_version: str = "0.1"
    items: list[dict[str, Any]] = Field(default_factory=list, max_length=200)


class NodeProfile(_Strict):
    """Read-only profile: legacy node_view fields plus observed node metrics."""

    node_id: str
    name: str
    host: str
    api_base: str
    roles: list[str]
    max_agents: int
    enabled: bool
    ssh_port: int
    ssh_user: str
    fingerprint: str | None
    key_mask: str
    has_key: bool
    has_token: bool
    approval_state: str
    added_by: str | None
    owner_id: str
    created_at: str | None
    updated_at: str | None
    last_seen_at: str | None
    metrics: NodeMetrics


class NodeProfileEnvelope(_Strict):
    schema_version: Literal["0.2"] = "0.2"
    node: NodeProfile


def _keys(request: Request) -> CryptoKeyRing:
    keys = getattr(request.app.state, "credential_keys", None)
    if not isinstance(keys, CryptoKeyRing):
        raise SwarmError(ErrorCode.dependency_unavailable)
    return keys


def _actor(auth: AuthContext) -> tuple[str, uuid.UUID]:
    if auth.is_owner and auth.owner_id is not None:
        return roy_nodes.OWNER, auth.owner_id
    if auth.principal_kind is PrincipalKind.owner:
        raise SwarmError(ErrorCode.forbidden)
    if str(auth.principal_kind) == roy_nodes.OPERATOR:
        return roy_nodes.OPERATOR, auth.principal_id
    raise SwarmError(ErrorCode.forbidden)


def _owner(auth: AuthContext) -> uuid.UUID:
    role, actor_id = _actor(auth)
    if role != roy_nodes.OWNER:
        raise SwarmError(ErrorCode.forbidden)
    return actor_id


def _error(exc: roy_nodes.NodeError) -> SwarmError:
    return SwarmError(ErrorCode.validation_error, str(exc))


async def _body[M: BaseModel](request: Request, model: type[M]) -> M:
    try:
        return model.model_validate_json(await read_body(request))
    except ValidationError:
        raise SwarmError(ErrorCode.validation_error) from None


def _response(payload: dict[str, Any], status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        {"schema_version": "0.2", **payload},
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/roy/nodes/export")
async def export_nodes(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = _owner(auth)
    async with transaction(sessionmaker_of(request)) as session:
        nodes = await roy_nodes.list_nodes(session)
    return roy_nodes.export_nodes([node for node in nodes if node.get("owner_id") == str(owner)])


@router.get("/api/roy/nodes/{node_id}", response_model=NodeProfileEnvelope)
async def get_node_profile(
    request: Request, node_id: uuid.UUID, auth: AuthContext = Depends(authenticate)
) -> JSONResponse:
    owner = _owner(auth)
    async with transaction(sessionmaker_of(request)) as session:
        node = await roy_nodes.get_node_profile(session, node_id, owner_id=owner)
    profile = NodeProfileEnvelope(node=NodeProfile.model_validate(node))
    return _response(profile.model_dump(mode="json"))


@router.post("/api/roy/nodes/probe")
async def probe_node(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    _actor(auth)
    body = await _body(request, _Probe)
    try:
        target = roy_nodes.SshTarget(
            roy_nodes.validate_host(body.host),
            roy_nodes.validate_port(body.port),
            "root",
        )
        result = await asyncio.to_thread(roy_nodes.probe_host_key, target)
    except roy_nodes.NodeError as exc:
        raise _error(exc) from None
    return _response({"probe": result})


@router.post("/api/roy/nodes")
async def add_node(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    role, actor_id = _actor(auth)
    body = await _body(request, _NodeAdd)
    payload = body.model_dump()
    payload["ssh_private_key"] = body.ssh_private_key.get_secret_value()
    try:
        async with transaction(sessionmaker_of(request)) as session:
            node = await roy_nodes.create_node(
                session,
                payload,
                actor_id=actor_id,
                actor_role=role,
                keys=_keys(request),
                owner_id=auth.owner_id,
            )
    except roy_nodes.NodeError as exc:
        raise _error(exc) from None
    return _response({"node": node}, status_code=201)


@router.post("/api/roy/nodes/import")
async def import_nodes(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    _actor(auth)
    body = await _body(request, _Import)
    try:
        async with transaction(sessionmaker_of(request)) as session:
            result = await roy_nodes.import_nodes(
                session,
                {"items": body.items},
                owner_id=auth.owner_id,
            )
    except roy_nodes.NodeError as exc:
        raise _error(exc) from None
    return _response(result)


@router.post("/api/roy/nodes/{node_id}/approve")
async def approve_node(
    request: Request, node_id: uuid.UUID, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    owner = _owner(auth)
    try:
        async with transaction(sessionmaker_of(request)) as session:
            node = await roy_nodes.approve_node(session, node_id, owner_id=owner)
    except roy_nodes.NodeError as exc:
        raise _error(exc) from None
    return _response({"node": node})


@router.post("/api/roy/nodes/{node_id}/install")
async def install_node(
    request: Request, node_id: uuid.UUID, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    role, actor_id = _actor(auth)
    body = await _body(request, _Install)
    try:
        async with transaction(sessionmaker_of(request)) as session:
            result = await roy_nodes.install_node(
                session,
                node_id,
                keys=_keys(request),
                confirm_fingerprint=body.confirm_fingerprint,
                timeout_sec=body.timeout_sec,
                actor_id=actor_id,
                actor_role=role,
            )
    except roy_nodes.NodeError as exc:
        raise _error(exc) from None
    return _response(result)


@router.post("/api/roy/nodes/{node_id}/enabled")
async def set_enabled(
    request: Request, node_id: uuid.UUID, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    _actor(auth)
    body = await _body(request, _Enabled)
    try:
        async with transaction(sessionmaker_of(request)) as session:
            node = await roy_nodes.set_enabled(session, node_id, enabled=body.enabled)
    except roy_nodes.NodeError as exc:
        raise _error(exc) from None
    return _response({"node": node})


@router.post("/api/roy/nodes/{node_id}/key")
async def set_node_key(
    request: Request, node_id: uuid.UUID, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    role, actor_id = _actor(auth)
    body = await _body(request, _NodeKey)
    payload = {
        "ssh_private_key": body.ssh_private_key.get_secret_value(),
        "ssh_fingerprint": body.ssh_fingerprint,
    }
    try:
        async with transaction(sessionmaker_of(request)) as session:
            node = await roy_nodes.set_node_key(
                session,
                node_id,
                payload,
                keys=_keys(request),
                actor_id=actor_id,
                actor_role=role,
            )
    except roy_nodes.NodeError as exc:
        raise _error(exc) from None
    return _response({"node": node})


@router.delete("/api/roy/nodes/{node_id}")
async def delete_node(
    request: Request, node_id: uuid.UUID, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    role, actor_id = _actor(auth)
    try:
        async with transaction(sessionmaker_of(request)) as session:
            node = await roy_nodes.delete_node(session, node_id, actor_id=actor_id, actor_role=role)
    except roy_nodes.NodeError as exc:
        raise _error(exc) from None
    return _response({"node": node})
