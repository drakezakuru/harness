"""API добавления сервера: probe ресурсов, автоустановка, метрики, токен и секреты узла.

Модуль подключается автоматически (`api/discovery.py` находит `router` в `api/routes/`),
общие файлы не правятся. Пути уникальны и не перекрывают `api/routes/roy_nodes.py`.

Владелец: добавление/установка/секреты. Агент: только секреты своего узла и своих зон
по `Authorization: Bearer <node-token>`.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext, bearer_token
from swarmdeck.api.commanding import read_body
from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.core.db import transaction
from swarmdeck.roy_control import nodes as core_nodes
from swarmdeck.services import roy_node_provisioning as provisioning
from swarmdeck.services import roy_node_secrets as node_secrets
from swarmdeck.services import roy_nodes
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.wire.errors import ErrorCode, SwarmError

router = APIRouter()


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _ProbeResources(_Strict):
    host: str = Field(max_length=253)
    port: int = 22
    ssh_user: str = Field(default="root", max_length=32)
    ssh_private_key: SecretStr
    ssh_fingerprint: str | None = Field(default=None, max_length=100)
    confirm_fingerprint: bool = False
    timeout_sec: float = Field(default=30.0, ge=5, le=300)


class _Provision(_Strict):
    name: str = Field(max_length=64)
    host: str = Field(max_length=253)
    port: int = 22
    ssh_user: str = Field(default="root", max_length=32)
    api_base: str = Field(default="http://127.0.0.1:8000", max_length=500)
    roles: list[str] = Field(default_factory=lambda: ["swarmdeck"])
    max_agents: int = 0
    ssh_private_key: SecretStr
    ssh_fingerprint: str | None = Field(default=None, max_length=100)
    auto_install: bool = True
    confirm_fingerprint: bool = False
    timeout_sec: float = Field(default=180.0, ge=10, le=900)
    min_ram_free_mb: int = Field(default=provisioning.DEFAULT_MIN_RAM_MB, ge=0, le=1_048_576)
    min_disk_free_gb: float = Field(default=provisioning.DEFAULT_MIN_DISK_GB, ge=0, le=1_048_576)
    max_load1: float = Field(default=provisioning.DEFAULT_MAX_LOAD1, ge=0, le=1024)


class _InstallMeasure(_Strict):
    confirm_fingerprint: bool = False
    timeout_sec: float = Field(default=180.0, ge=10, le=900)
    min_ram_free_mb: int = Field(default=provisioning.DEFAULT_MIN_RAM_MB, ge=0, le=1_048_576)
    min_disk_free_gb: float = Field(default=provisioning.DEFAULT_MIN_DISK_GB, ge=0, le=1_048_576)
    max_load1: float = Field(default=provisioning.DEFAULT_MAX_LOAD1, ge=0, le=1024)


class _SecretPut(_Strict):
    zone: str = Field(max_length=32)
    value: SecretStr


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


def _error(exc: Exception) -> SwarmError:
    return SwarmError(ErrorCode.validation_error, str(exc))


async def _node_of(request: Request) -> core_nodes.NodeContext:
    token = bearer_token(request)
    async with transaction(sessionmaker_of(request)) as session:
        return await core_nodes.authenticate(session, token)


def _node_scope(node: core_nodes.NodeContext) -> node_secrets.SecretScope:
    return node_secrets.SecretScope(actor_node_id=node.node_id, zones=tuple(node.roles))


@router.post("/api/roy/nodes/probe-resources")
async def probe_resources(
    request: Request, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    _actor(auth)
    body = await _body(request, _ProbeResources)
    try:
        target = roy_nodes.SshTarget(
            roy_nodes.validate_host(body.host),
            roy_nodes.validate_port(body.port),
            roy_nodes.validate_user(body.ssh_user),
        )
        result = await asyncio.to_thread(
            provisioning.probe_resources,
            target,
            body.ssh_private_key.get_secret_value(),
            body.ssh_fingerprint,
            confirm_fingerprint=body.confirm_fingerprint,
            timeout_sec=body.timeout_sec,
        )
    except roy_nodes.NodeError as exc:
        raise _error(exc) from None
    return _response({"probe": result})


@router.post("/api/roy/nodes/provision", status_code=201)
async def provision_node(
    request: Request, auth: AuthContext = Depends(authenticate)
) -> JSONResponse:
    owner = _owner(auth)
    body = await _body(request, _Provision)
    payload: dict[str, Any] = {
        "name": body.name,
        "host": body.host,
        "port": body.port,
        "ssh_user": body.ssh_user,
        "api_base": body.api_base,
        "roles": body.roles,
        "max_agents": body.max_agents,
        "ssh_private_key": body.ssh_private_key.get_secret_value(),
        "ssh_fingerprint": body.ssh_fingerprint,
    }
    try:
        async with transaction(sessionmaker_of(request)) as session:
            result = await provisioning.provision_node(
                session,
                payload,
                actor_id=owner,
                keys=_keys(request),
                owner_id=auth.owner_id,
                auto_install=body.auto_install,
                confirm_fingerprint=body.confirm_fingerprint,
                timeout_sec=body.timeout_sec,
                min_ram_free_mb=body.min_ram_free_mb,
                min_disk_free_gb=body.min_disk_free_gb,
                max_load1=body.max_load1,
            )
    except roy_nodes.NodeError as exc:
        raise _error(exc) from None
    except provisioning.ProvisionError as exc:
        raise _error(exc) from None
    return _response(result, status_code=201 if result.get("ok") else 200)


@router.post("/api/roy/nodes/{node_id}/install-and-measure")
async def install_and_measure(
    request: Request, node_id: uuid.UUID, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    owner = _owner(auth)
    body = await _body(request, _InstallMeasure)
    try:
        async with transaction(sessionmaker_of(request)) as session:
            result = await provisioning.install_and_measure(
                session,
                node_id,
                keys=_keys(request),
                confirm_fingerprint=body.confirm_fingerprint,
                timeout_sec=body.timeout_sec,
                min_ram_free_mb=body.min_ram_free_mb,
                min_disk_free_gb=body.min_disk_free_gb,
                max_load1=body.max_load1,
                owner_id=owner,
            )
    except roy_nodes.NodeError as exc:
        raise _error(exc) from None
    except provisioning.ProvisionError as exc:
        raise _error(exc) from None
    return _response(result)


@router.post("/api/roy/nodes/{node_id}/rotate-node-token")
async def rotate_node_token(
    request: Request, node_id: uuid.UUID, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    _owner(auth)
    try:
        async with transaction(sessionmaker_of(request)) as session:
            token = await provisioning.rotate_node_token(session, node_id, keys=_keys(request))
            node = await roy_nodes.get_node(session, node_id)
    except (roy_nodes.NodeError, provisioning.ProvisionError) as exc:
        raise _error(exc) from None
    return _response({"node": node, "node_token": token})


@router.get("/api/roy/nodes/{node_id}/metrics/latest")
async def latest_metrics(
    request: Request, node_id: uuid.UUID, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    _actor(auth)
    async with transaction(sessionmaker_of(request)) as session:
        metrics = await provisioning.latest_metrics(session, node_id)
    return _response({"metrics": metrics})


@router.put("/api/roy/nodes/{node_id}/secrets/{name}")
async def put_secret(
    request: Request, node_id: uuid.UUID, name: str, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    actor = _owner(auth)
    body = await _body(request, _SecretPut)
    try:
        async with transaction(sessionmaker_of(request)) as session:
            secret = await node_secrets.put_node_secret(
                session,
                node_id=node_id,
                zone=body.zone,
                name=name,
                value=body.value.get_secret_value(),
                keys=_keys(request),
                actor_id=actor,
            )
    except node_secrets.SecretError as exc:
        raise _error(exc) from None
    return _response({"secret": secret})


@router.get("/api/roy/nodes/{node_id}/secrets")
async def list_secrets(
    request: Request,
    node_id: uuid.UUID,
    zone: str | None = Query(default=None),
    auth: AuthContext = Depends(authenticate),
) -> dict[str, Any]:
    _owner(auth)
    try:
        async with transaction(sessionmaker_of(request)) as session:
            items = await node_secrets.list_node_secrets(
                session, node_id=node_id, zone=zone, scope=node_secrets.SecretScope()
            )
    except node_secrets.SecretError as exc:
        raise _error(exc) from None
    return _response({"items": items})


@router.delete("/api/roy/nodes/{node_id}/secrets/{name}")
async def delete_secret(
    request: Request, node_id: uuid.UUID, name: str, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    _owner(auth)
    try:
        async with transaction(sessionmaker_of(request)) as session:
            secret = await node_secrets.delete_node_secret(
                session, node_id=node_id, name=name, scope=node_secrets.SecretScope()
            )
    except node_secrets.SecretError as exc:
        raise _error(exc) from None
    return _response({"deleted": secret})


@router.get("/api/roy/node-secrets")
async def agent_list_secrets(
    request: Request, zone: str | None = Query(default=None), node: core_nodes.NodeContext = Depends(_node_of)
) -> dict[str, Any]:
    try:
        async with transaction(sessionmaker_of(request)) as session:
            items = await node_secrets.list_node_secrets(
                session, zone=zone, scope=_node_scope(node)
            )
    except node_secrets.SecretError as exc:
        raise _error(exc) from None
    return _response({"node": node.name, "items": items})


@router.get("/api/roy/node-secrets/{name}")
async def agent_read_secret(
    request: Request,
    name: str,
    zone: str = Query(...),
    node: core_nodes.NodeContext = Depends(_node_of),
) -> dict[str, Any]:
    try:
        async with transaction(sessionmaker_of(request)) as session:
            secret = await node_secrets.read_node_secret(
                session,
                name=name,
                zone=zone,
                keys=_keys(request),
                scope=_node_scope(node),
            )
    except node_secrets.SecretError as exc:
        raise _error(exc) from None
    return _response({"secret": secret})