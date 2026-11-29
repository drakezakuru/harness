"""Служебная поверхность хоста: готовность сети (C14), метрики и lease'ы ресурсов (C12), обзор ресурсов для владельца.

Личность службы приходит из канала (`service_kind`), не из тела. Проверяющий хоста (`hostctl`) объявляет ожидания и
сообщает факты проверки, но состояние `ready` назначает сервис. Actuator (`sandbox_actuator`) сообщает метрики,
активирует lease и подтверждает освобождение. Физические ссылки наружу владельцу не отдаются.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt, StrictStr, model_validator

from swarmdeck.api.app import authenticate, authenticate_service, sessionmaker_of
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
from swarmdeck.core.models.core import SystemControl
from swarmdeck.core.models.resources import ResourceProfile
from swarmdeck.services import readiness, resources, system
from swarmdeck.services.commands import Outcome
from swarmdeck.services.common import db_now, load_singleton
from swarmdeck.wire.c12_resource import ResourceLease, ResourceRequest, ResourceUsage
from swarmdeck.wire.c14_readiness import DockerBackend, FlowSpec, Name, ReadinessReport
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError
from swarmdeck.wire.types import ID, Count, Digest, int_to_rev, parse_time, rev_to_int

router = APIRouter()

CONTEXT_WRITERS = frozenset({"hostctl"})
METRICS_WRITERS = frozenset({"hostctl", "sandbox_actuator"})
LEASE_WRITERS = frozenset({"sandbox_actuator"})
_SINGLETON = uuid.UUID(int=1)


def service_of(auth: AuthContext, allowed: frozenset[str]) -> str:
    if auth.service_kind is None or auth.service_kind not in allowed:
        raise SwarmError(ErrorCode.forbidden)
    return auth.service_kind


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class HostContextPayload(_Strict):
    """Только объявленные поля; явный null и пустое тело — ошибка (значение «не задано» не равно «сбросить»)."""

    environment: Name | None = None
    boot_id: ID | None = None
    network_generation: StrictInt | None = None
    policy_digest: Digest | None = None
    docker_backend: DockerBackend | None = None
    required_flows: list[FlowSpec] | None = None
    readiness_ttl_ms: StrictInt | None = None

    @model_validator(mode="after")
    def _only_set_values(self) -> HostContextPayload:
        if not self.model_fields_set or any(getattr(self, name) is None for name in self.model_fields_set):
            raise ValueError("fields")
        return self


class MetricsPayload(_Strict):
    """`null` — «не измерено»; измеренный ноль — это ноль."""

    ram_free_bytes: Count | None = None
    cpu_free_millicores: Count | None = None
    pids_free: Count | None = None
    disk_free_bytes: Count | None = None
    inodes_free: Count | None = None


class ActivatePayload(_Strict):
    physical_ref: StrictStr


class ReleasePayload(_Strict):
    ack_id: ID
    absence_confirmed: StrictBool


class EmptyPayload(_Strict):
    pass


def _lease_scope(lease_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(lease_id)
    except ValueError:
        raise SwarmError(ErrorCode.not_found) from None


def _lease_outcome(lease: ResourceLease) -> Outcome:
    return Outcome(
        entity_type="resource_lease",
        entity_id=uuid.UUID(lease.resource_lease_id),
        revision=rev_to_int(lease.revision),
        result=lease.model_dump(mode="json"),
    )


@router.post("/internal/host/context")
async def declare_context(request: Request, auth: AuthContext = Depends(authenticate_service)) -> JSONResponse:
    service_of(auth, CONTEXT_WRITERS)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(HostContextPayload, envelope)
    changes: dict[str, Any] = {name: getattr(payload, name) for name in payload.model_fields_set}
    if "docker_backend" in changes:
        changes["docker_backend"] = changes["docker_backend"].value

    async def handler(session) -> Outcome:
        view = await readiness.declare_host_context(session, expected_revision=revision, **changes)
        return Outcome(
            entity_type="host_context",
            entity_id=_SINGLETON,
            revision=rev_to_int(view.revision),
            result={
                "revision": view.revision, "environment": view.environment, "boot_id": view.boot_id,
                "network_generation": view.network_generation, "policy_digest": view.policy_digest,
                "docker_backend": view.docker_backend, "readiness_ttl_ms": view.readiness_ttl_ms,
                "required_flows": [flow.model_dump(mode="json") for flow in view.required_flows],
            },
        )

    return await execute(
        request, auth=auth, command_kind="host.context", target_scope="host", target_id=None,
        envelope=envelope, payload=payload, handler=handler,
    )


@router.post("/internal/host/readiness")
async def record_readiness(request: Request, auth: AuthContext = Depends(authenticate_service)) -> JSONResponse:
    service_of(auth, CONTEXT_WRITERS)
    envelope = await read_envelope(request)
    require_create(envelope)
    report = parse_payload(ReadinessReport, envelope)

    async def handler(session) -> Outcome:
        record = await readiness.record_readiness(session, report)
        return Outcome(
            entity_type="network_readiness", entity_id=uuid.UUID(record.readiness_id), revision=1,
            result=record.model_dump(mode="json"),
        )

    return await execute(
        request, auth=auth, command_kind="host.readiness", target_scope="host", target_id=None,
        envelope=envelope, payload=report, handler=handler,
    )


@router.post("/internal/resources/metrics")
async def record_metrics(request: Request, auth: AuthContext = Depends(authenticate_service)) -> JSONResponse:
    service_of(auth, METRICS_WRITERS)
    envelope = await read_envelope(request)
    require_create(envelope)
    payload = parse_payload(MetricsPayload, envelope)

    async def handler(session) -> Outcome:
        await resources.record_metrics(session, **payload.model_dump())
        return Outcome(entity_type="resource_metrics", entity_id=_SINGLETON, revision=1, result={"recorded": True})

    return await execute(
        request, auth=auth, command_kind="resources.metrics", target_scope="host", target_id=None,
        envelope=envelope, payload=payload, handler=handler,
    )


@router.post("/internal/resources/leases/{lease_id}/activate")
async def activate_lease(lease_id: str, request: Request, auth: AuthContext = Depends(authenticate_service)) -> JSONResponse:
    service_of(auth, LEASE_WRITERS)
    target = _lease_scope(lease_id)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(ActivatePayload, envelope)

    async def handler(session) -> Outcome:
        return _lease_outcome(
            await resources.activate(session, target, expected_revision=revision, physical_ref=payload.physical_ref)
        )

    return await execute(
        request, auth=auth, command_kind="resources.activate", target_scope=f"lease:{target}", target_id=target,
        envelope=envelope, payload=payload, handler=handler,
    )


@router.post("/internal/resources/leases/{lease_id}/renew")
async def renew_lease(lease_id: str, request: Request, auth: AuthContext = Depends(authenticate_service)) -> JSONResponse:
    service_of(auth, LEASE_WRITERS)
    target = _lease_scope(lease_id)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(EmptyPayload, envelope)

    async def handler(session) -> Outcome:
        return _lease_outcome(await resources.renew(session, target, expected_revision=revision))

    return await execute(
        request, auth=auth, command_kind="resources.renew", target_scope=f"lease:{target}", target_id=target,
        envelope=envelope, payload=payload, handler=handler,
    )


@router.post("/internal/resources/leases/{lease_id}/release")
async def confirm_release(lease_id: str, request: Request, auth: AuthContext = Depends(authenticate_service)) -> JSONResponse:
    """Actuator подтверждает: процесса/контекста/выделений больше нет. Допустимо только для lease в `releasing`."""
    service_of(auth, LEASE_WRITERS)
    target = _lease_scope(lease_id)
    envelope = await read_envelope(request)
    require_create(envelope)
    payload = parse_payload(ReleasePayload, envelope)
    if payload.absence_confirmed is not True:
        raise SwarmError(
            ErrorCode.validation_error, field_errors=[FieldError(field="absence_confirmed", code="must_be_true")]
        )

    async def handler(session) -> Outcome:
        return _lease_outcome(
            await resources.confirm_released(
                session, target, ack_id=uuid.UUID(payload.ack_id), absence_confirmed=True
            )
        )

    return await execute(
        request, auth=auth, command_kind="resources.release", target_scope=f"lease:{target}", target_id=target,
        envelope=envelope, payload=payload, handler=handler,
    )


class ProfilePayload(_Strict):
    caps: ResourceRequest
    executor: ResourceRequest
    metrics_max_age_ms: StrictInt | None = None


class DispatchPayload(_Strict):
    ready: StrictBool


@router.get("/internal/host/state")
async def host_state(request: Request, auth: AuthContext = Depends(authenticate_service)) -> JSONResponse:
    """Ревизии и эпохи, нужные проверяющему хоста для команд и отчёта; потолки и ресурсные ссылки не отдаются."""
    service_of(auth, CONTEXT_WRITERS)
    async with transaction(sessionmaker_of(request)) as session:
        view = await readiness.get_host_context(session)
        control = await load_singleton(session, SystemControl)
        profile = await load_singleton(session, ResourceProfile)
        status = await readiness.evaluate(session)
        expires_in_ms = None
        if status.readiness is not None:
            expires_in_ms = int((parse_time(status.readiness.expires_at) - await db_now(session)).total_seconds() * 1000)
    return JSONResponse({
        "schema_version": "0.2", "context_revision": view.revision, "environment": view.environment,
        "network_generation": view.network_generation, "restore_epoch": int_to_rev(control.restore_epoch),
        "system_revision": int_to_rev(control.revision), "dispatch_ready": control.dispatch_ready,
        "resource_profile_revision": int_to_rev(profile.revision), "profile_configured": profile.configured,
        "context": {
            "boot_id": view.boot_id, "policy_digest": view.policy_digest, "docker_backend": view.docker_backend,
            "readiness_ttl_ms": view.readiness_ttl_ms,
            "flows_digest": readiness.flows_digest([flow.model_dump(mode="json") for flow in view.required_flows]),
        },
        "readiness": {"valid": status.valid, "reasons": list(status.reasons), "expires_in_ms": expires_in_ms},
    })


@router.post("/internal/resources/profile")
async def configure_profile(request: Request, auth: AuthContext = Depends(authenticate_service)) -> JSONResponse:
    service_of(auth, CONTEXT_WRITERS)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(ProfilePayload, envelope)

    async def handler(session) -> Outcome:
        new_revision = await resources.configure_profile(
            session, expected_revision=revision, caps=payload.caps, executor=payload.executor,
            metrics_max_age_ms=payload.metrics_max_age_ms,
        )
        return Outcome(entity_type="resource_profile", entity_id=_SINGLETON, revision=rev_to_int(new_revision), result={"revision": new_revision})

    return await execute(
        request, auth=auth, command_kind="resources.profile", target_scope="host", target_id=None,
        envelope=envelope, payload=payload, handler=handler,
    )


@router.post("/internal/host/dispatch")
async def set_dispatch(request: Request, auth: AuthContext = Depends(authenticate_service)) -> JSONResponse:
    """Проверяющий хоста открывает запуск только при действующей готовности сети; закрыть можно всегда."""
    service_of(auth, CONTEXT_WRITERS)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(DispatchPayload, envelope)

    async def handler(session) -> Outcome:
        if payload.ready and not (await readiness.evaluate(session)).valid:
            raise SwarmError(ErrorCode.network_not_ready)
        snapshot = await system.set_dispatch_ready(session, expected_revision=revision, ready=payload.ready)
        return Outcome(
            entity_type="system_control", entity_id=_SINGLETON, revision=rev_to_int(snapshot.revision),
            result={"revision": snapshot.revision, "dispatch_ready": snapshot.dispatch_ready},
        )

    return await execute(
        request, auth=auth, command_kind="host.dispatch", target_scope="host", target_id=None,
        envelope=envelope, payload=payload, handler=handler,
    )


class ResourcesView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = "0.2"
    usage: ResourceUsage
    leases: list[ResourceLease]


_FLOW_VERDICT = {"allow_verified": "разрешён и подтверждён", "deny_verified": "закрыт и подтверждён", "failed": "не подтверждён"}


@router.get("/api/host")
async def get_host(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    """Для владельца: готова ли сеть хоста и что именно проверено (потоки словами, без адресов и физических ссылок)."""
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        view = await readiness.get_host_context(session)
        status = await readiness.evaluate(session)
    record = status.readiness
    results = {item.flow_id: item.result.value for item in record.flow_results} if record is not None else {}
    flows = [
        {
            "flow_id": flow.flow_id, "purpose": flow.purpose, "decision": flow.decision.value, "family": flow.address_family.value,
            "result": results.get(flow.flow_id), "verdict": _FLOW_VERDICT.get(results.get(flow.flow_id) or "", "не проверялся"),
        }
        for flow in view.required_flows
    ]
    return JSONResponse(
        {
            "schema_version": "0.2",
            "data": {
                "environment": view.environment, "docker_backend": view.docker_backend, "network_generation": view.network_generation,
                "ready": status.valid, "reasons": list(status.reasons),
                "verified_at": None if record is None else record.verified_at, "expires_at": None if record is None else record.expires_at,
                "ipv4": None if record is None else record.ipv4.value, "ipv6": None if record is None else record.ipv6.value,
                "limitations": [] if record is None else record.limitations, "flows": flows,
            },
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/resources", response_model=ResourcesView)
async def get_resources(request: Request, auth: AuthContext = Depends(authenticate)) -> ResourcesView:
    """Для владельца: потолки, занятое и живые lease'ы — объёмы и состояние, без физических ссылок."""
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        usage = await resources.get_usage(session)
        leases = await resources.list_leases(session)
    return ResourcesView(usage=usage, leases=[lease.public_view() for lease in leases])
