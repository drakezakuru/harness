"""HTTP-поверхность панели роя (волна 3): монитор, очередь, настройки, аудит, живой лог.

Маршруты монтируются в `create_app` отдельной строкой (см. REPORT.md). Мутации идут
через общий конверт команд C02 (`execute`) и проверяют read-only на время миграций.
Живой лог отдаётся SSE; при отсутствии таблицы `roy_agent_events` он читает хвост
файла агента из `agent_registry` с байтовым курсором.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr
from sqlalchemy import text

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import execute, parse_payload, read_envelope, require_revision
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import roy_control, tasks
from swarmdeck.services.commands import Outcome
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import rev_to_int

router = APIRouter()
_STREAM_POLL = 0.7
_HEARTBEAT_SECONDS = 15.0


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", protected_namespaces=())


class ReadOnlyStatus(_Strict):
    active: StrictBool
    reason: StrictStr | None = None
    since: StrictStr | None = None
    source: Literal["none", "database", "environment", "migration", "fail_closed"]


class FeatureFlags(_Strict):
    schema_version: Literal["0.2"] = "0.2"
    revision: StrictStr
    updated_at: StrictStr | None
    flags: dict[str, StrictBool]
    source: Literal["database", "defaults"]


class FeatureFlagsPayload(_Strict):
    flags: dict[str, StrictBool]


class RoySettings(_Strict):
    schema_version: Literal["0.2"] = "0.2"
    revision: StrictStr
    updated_at: StrictStr | None
    persisted: StrictBool
    budget_limit_usd: float
    budget_window_hours: StrictInt
    max_agents: StrictInt | None
    max_agents_hard_cap: StrictInt
    ram_min_free_mb: StrictInt
    cpu_max_load1: float
    disk_min_free_gb: float
    models: list[StrictStr]
    storage_hot_days: StrictInt
    archive_enabled: StrictBool
    home_retention_days: StrictInt
    log_max_mb: StrictInt
    log_files: StrictInt
    telemetry_enabled: StrictBool
    telemetry_endpoint: StrictStr | None
    role_permissions: dict[str, list[StrictStr]]


class RoySettingsPayload(_Strict):
    budget_limit_usd: float
    budget_window_hours: StrictInt
    max_agents: StrictInt | None
    max_agents_hard_cap: StrictInt
    ram_min_free_mb: StrictInt
    cpu_max_load1: float
    disk_min_free_gb: float
    models: list[StrictStr]
    storage_hot_days: StrictInt
    archive_enabled: StrictBool
    home_retention_days: StrictInt
    log_max_mb: StrictInt
    log_files: StrictInt
    telemetry_enabled: StrictBool
    telemetry_endpoint: StrictStr | None
    role_permissions: dict[str, list[StrictStr]]


class NodeMetrics(_Strict):
    load1: float | None
    load5: float | None
    ram_free_mb: StrictInt | None
    ram_total_mb: StrictInt | None
    disk_free_gb: float | None
    agents_running: StrictInt | None
    agents_max: StrictInt | None
    measured_at: StrictStr | None


class RoyNode(_Strict):
    node_id: StrictStr
    name: StrictStr
    host: StrictStr
    roles: list[StrictStr]
    max_agents: StrictInt
    enabled: StrictBool
    online: StrictBool
    queue_depth: StrictInt
    metrics: NodeMetrics
    source: Literal["database", "fallback"]


class NodeList(_Strict):
    schema_version: Literal["0.2"] = "0.2"
    items: list[RoyNode]


class RoyJob(_Strict):
    job_id: StrictStr
    task_id: StrictStr
    title: StrictStr
    prompt: StrictStr
    zone: StrictStr
    role: StrictStr
    model: StrictStr | None
    bridge: StrictStr | None
    budget_limit: StrictStr | None
    requires: dict[str, Any]
    node_pin: StrictStr | None
    state: StrictStr
    priority: StrictInt
    revision: StrictStr
    enqueued_at: StrictStr | None
    updated_at: StrictStr | None
    retry_of: StrictStr | None
    result: dict[str, Any] | None = None
    result_reason: StrictStr | None
    reason: StrictStr | None


class JobList(_Strict):
    schema_version: Literal["0.2"] = "0.2"
    items: list[RoyJob]
    next_cursor: StrictStr | None


class RoyAgent(_Strict):
    agent_id: StrictStr
    name: StrictStr
    role: StrictStr
    goal: StrictStr
    launch_method: StrictStr
    status: StrictStr
    task_id: StrictStr | None
    log_path: StrictStr | None
    pid: StrictInt | None
    alive: StrictBool
    heartbeat_age_seconds: StrictInt | None
    registered_at: StrictStr
    updated_at: StrictStr
    finished_at: StrictStr | None
    last_steer_at: StrictStr | None
    revision: StrictStr
    node_name: StrictStr
    paused: StrictBool
    # Режим «мышления» роли задачи: с ним агент запущен (`--variant`).
    reasoning_effort: StrictStr | None = None


class AgentList(_Strict):
    schema_version: Literal["0.2"] = "0.2"
    items: list[RoyAgent]


class JobCreatePayload(_Strict):
    title: StrictStr | None = Field(default=None, max_length=200)
    prompt: StrictStr = Field(min_length=1, max_length=20_000)
    zone: Literal["swarmdeck", "site", "game"] = "swarmdeck"
    role: StrictStr = "researcher"
    model: StrictStr | None = Field(default=None, max_length=200)
    bridge: StrictStr | None = Field(default=None, max_length=200)
    budget_limit: StrictStr | None = Field(default=None, max_length=64)
    priority: StrictInt = Field(default=0, ge=-1000, le=1000)
    requires: dict[str, StrictInt] = Field(default_factory=dict)
    node_pin: uuid.UUID | None = None


class JobActionPayload(_Strict):
    expected_revision: StrictStr | None = None
    subtree: StrictBool = False


class AuditItem(_Strict):
    audit_id: StrictStr
    actor_id: StrictStr
    action: StrictStr
    entity_type: StrictStr
    entity_id: StrictStr
    before_state: dict[str, Any]
    after_state: dict[str, Any]
    revision: StrictStr
    occurred_at: StrictStr | None
    hash: StrictStr | None
    prev_hash: StrictStr | None


class AuditPage(_Strict):
    schema_version: Literal["0.2"] = "0.2"
    items: list[AuditItem]
    next_cursor: StrictStr | None
    chain_supported: StrictBool


class ChainVerification(_Strict):
    schema_version: Literal["0.2"] = "0.2"
    supported: StrictBool
    ok: StrictBool | None
    checked: StrictInt
    reason: StrictStr | None = None
    legacy: StrictInt = 0
    broken_audit_id: StrictStr | None = None


class AgentAction(_Strict):
    schema_version: Literal["0.2"] = "0.2"
    agent_id: StrictStr
    action: StrictStr
    paused: StrictBool | None = None


# ---------------------------------------------------------------------------
# Чтение


@router.get("/api/roy/status", response_model=ReadOnlyStatus)
async def get_status(request: Request, auth: AuthContext = Depends(authenticate)) -> ReadOnlyStatus:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return ReadOnlyStatus.model_validate(await roy_control.read_only_status(session))


@router.get("/api/roy/features", response_model=FeatureFlags)
async def get_features(request: Request, auth: AuthContext = Depends(authenticate)) -> FeatureFlags:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return FeatureFlags.model_validate(await roy_control.get_feature_flags(session))


@router.patch("/api/roy/features", response_model=FeatureFlags)
async def patch_features(request: Request, auth: AuthContext = Depends(authenticate)):
    owner_id = owner_of(auth)
    envelope = await read_envelope(request)
    expected_revision = require_revision(envelope)
    payload = parse_payload(FeatureFlagsPayload, envelope)

    async def handler(session) -> Outcome:
        flags = await roy_control.set_feature_flags(
            session,
            payload.flags,
            expected_revision=expected_revision,
            actor_id=owner_id,
        )
        return Outcome(
            entity_type="roy_panel",
            entity_id=uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/roy/panel/features"),
            revision=rev_to_int(flags["revision"]),
            result=flags,
        )

    return await execute(
        request,
        auth=auth,
        command_kind="roy.features.set",
        target_scope="roy:panel:features",
        target_id=uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/roy/panel/features"),
        envelope=envelope,
        payload=payload,
        handler=handler,
    )


@router.get("/api/roy/settings", response_model=RoySettings)
async def get_settings(request: Request, auth: AuthContext = Depends(authenticate)) -> RoySettings:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return RoySettings.model_validate(await roy_control.get_settings(session))


@router.patch("/api/roy/settings", response_model=RoySettings)
async def patch_settings(request: Request, auth: AuthContext = Depends(authenticate)):
    owner_id = owner_of(auth)
    envelope = await read_envelope(request)
    expected_revision = require_revision(envelope)
    payload = parse_payload(RoySettingsPayload, envelope)

    async def handler(session) -> Outcome:
        settings = await roy_control.set_settings(
            session,
            payload.model_dump(),
            expected_revision=expected_revision,
            actor_id=owner_id,
        )
        return Outcome(
            entity_type="roy_panel",
            entity_id=uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/roy/panel/settings"),
            revision=rev_to_int(settings["revision"]),
            result=settings,
        )

    return await execute(
        request,
        auth=auth,
        command_kind="roy.settings.set",
        target_scope="roy:panel:settings",
        target_id=uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/roy/panel/settings"),
        envelope=envelope,
        payload=payload,
        handler=handler,
    )


@router.get("/api/roy/nodes", response_model=NodeList)
async def get_nodes(request: Request, auth: AuthContext = Depends(authenticate)) -> NodeList:
    owner = owner_of(auth)
    from swarmdeck.services import roy_nodes
    async with transaction(sessionmaker_of(request)) as session:
        return NodeList(items=await roy_nodes.list_control_nodes(session, owner_id=owner))


@router.get("/api/roy/jobs", response_model=JobList)
async def get_jobs(
    request: Request,
    state: str | None = None,
    zone: str | None = None,
    node: str | None = None,
    limit: int = 100,
    cursor: str | None = None,
    auth: AuthContext = Depends(authenticate),
) -> JobList:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        data = await roy_control.list_jobs(
            session, state=state, zone=zone, node=node, limit=limit, cursor=cursor
        )
    return JobList.model_validate(data)


@router.get("/api/roy/agents", response_model=AgentList)
async def get_agents(request: Request, auth: AuthContext = Depends(authenticate)) -> AgentList:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        items = await roy_control.list_agents(session)
    return AgentList(items=[RoyAgent.model_validate(item) for item in items])


@router.get("/api/roy/audit", response_model=AuditPage)
async def get_audit(
    request: Request,
    limit: int = 100,
    cursor: str | None = None,
    action: str | None = None,
    actor: uuid.UUID | None = None,
    auth: AuthContext = Depends(authenticate),
) -> AuditPage:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        data = await roy_control.list_audit(
            session, limit=limit, cursor=cursor, action=action, actor=actor
        )
    return AuditPage.model_validate(data)


@router.post("/api/roy/audit/verify", response_model=ChainVerification)
async def verify_audit(
    request: Request, limit: int = 1000, auth: AuthContext = Depends(authenticate)
) -> ChainVerification:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        data = await roy_control.verify_audit_chain(session, limit=limit)
    return ChainVerification.model_validate(data)


# ---------------------------------------------------------------------------
# Запись


@router.post("/api/roy/jobs", response_model=RoyJob)
async def create_job(request: Request, auth: AuthContext = Depends(authenticate)):
    owner_id = owner_of(auth)
    envelope = await read_envelope(request)
    payload = parse_payload(JobCreatePayload, envelope)

    async def handler(session) -> Outcome:
        await roy_control.ensure_writable(session)
        snapshot = await tasks.create_task(
            session,
            goal=(f"{payload.title}\n\n{payload.prompt}" if payload.title else payload.prompt),
            created_by=owner_id,
            role=payload.role,
            params={
                "roy": {
                    "title": payload.title,
                    "zone": payload.zone,
                    "model": payload.model,
                    "bridge": payload.bridge,
                    "budget_limit": payload.budget_limit,
                    "priority": payload.priority,
                    "requires": payload.requires,
                    "node_pin": None if payload.node_pin is None else str(payload.node_pin),
                }
            },
            correlation_id=request.state.correlation_id,
        )
        task_id = uuid.UUID(str(snapshot.task_id))
        if await roy_control._has_table(session, "roy_job_specs"):  # noqa: SLF001 — общий модуль панели
            await session.execute(
                text(_JOB_SPEC_INSERT),
                {
                    "task_id": task_id,
                    "zone": payload.zone,
                    "role": payload.role,
                    "model": payload.model,
                    "bridge": payload.bridge,
                    "budget_limit": payload.budget_limit,
                    "requires": json.dumps(payload.requires),
                    "node_pin": payload.node_pin,
                    "owner_id": owner_id,
                },
            )
            await session.execute(
                text("UPDATE tasks SET priority = :priority WHERE id = :task_id"),
                {"priority": payload.priority, "task_id": task_id},
            )
        data = await roy_control.list_jobs(session, limit=200)
        job = next((item for item in data["items"] if item["job_id"] == str(task_id)), None)
        if job is None:
            raise SwarmError(ErrorCode.not_found)
        return Outcome(
            entity_type="task",
            entity_id=task_id,
            revision=rev_to_int(job["revision"]),
            result=job,
        )

    return await execute(
        request,
        auth=auth,
        command_kind="roy.job.create",
        target_scope="roy:jobs",
        target_id=uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/roy/jobs"),
        envelope=envelope,
        payload=payload,
        handler=handler,
        ok_status=201,
    )


_JOB_SPEC_INSERT = """
INSERT INTO roy_job_specs (task_id, zone, role, model, bridge, budget_limit, requires, node_pin, owner_id)
VALUES (:task_id, :zone, :role, :model, :bridge, :budget_limit, CAST(:requires AS jsonb), :node_pin, :owner_id)
ON CONFLICT (task_id) DO UPDATE SET
    zone = EXCLUDED.zone, role = EXCLUDED.role, model = EXCLUDED.model, bridge = EXCLUDED.bridge,
    budget_limit = EXCLUDED.budget_limit, requires = EXCLUDED.requires, node_pin = EXCLUDED.node_pin,
    owner_id = EXCLUDED.owner_id
"""


@router.post("/api/roy/jobs/{job_id}/cancel", response_model=RoyJob)
async def cancel_job(
    job_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)
):
    owner_of(auth)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(JobActionPayload, envelope)

    async def handler(session) -> Outcome:
        await roy_control.ensure_writable(session)
        snapshot = await tasks.cancel_task(
            session,
            job_id,
            expected_revision=revision,
            subtree=payload.subtree,
            correlation_id=request.state.correlation_id,
        )
        data = await roy_control.list_jobs(session, limit=200)
        job = next((item for item in data["items"] if item["job_id"] == str(job_id)), None)
        if job is None:
            raise SwarmError(ErrorCode.not_found)
        return Outcome(
            entity_type="task",
            entity_id=job_id,
            revision=rev_to_int(snapshot.revision),
            result=job,
        )

    return await execute(
        request,
        auth=auth,
        command_kind="roy.job.cancel",
        target_scope=f"roy:job:{job_id}",
        target_id=job_id,
        envelope=envelope,
        payload=payload,
        handler=handler,
    )


@router.post("/api/roy/jobs/{job_id}/retry", response_model=RoyJob)
async def retry_job(job_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    owner_of(auth)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(JobActionPayload, envelope)

    async def handler(session) -> Outcome:
        await roy_control.ensure_writable(session)
        snapshot = await tasks.retry_task(
            session,
            job_id,
            expected_revision=revision,
            correlation_id=request.state.correlation_id,
        )
        new_id = uuid.UUID(str(snapshot.task_id))
        data = await roy_control.list_jobs(session, limit=200)
        job = next((item for item in data["items"] if item["job_id"] == str(new_id)), None)
        if job is None:
            raise SwarmError(ErrorCode.not_found)
        return Outcome(
            entity_type="task",
            entity_id=new_id,
            revision=rev_to_int(job["revision"]),
            result=job,
        )

    return await execute(
        request,
        auth=auth,
        command_kind="roy.job.retry",
        target_scope=f"roy:job:{job_id}",
        target_id=job_id,
        envelope=envelope,
        payload=payload,
        handler=handler,
        ok_status=201,
    )


@router.post("/api/roy/agents/{agent_id}/pause", response_model=AgentAction)
async def pause_agent(
    agent_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)
) -> AgentAction:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        data = await roy_control.pause_agent(session, agent_id)
    return AgentAction.model_validate(data)


@router.post("/api/roy/agents/{agent_id}/resume", response_model=AgentAction)
async def resume_agent(
    agent_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)
) -> AgentAction:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        data = await roy_control.resume_agent(session, agent_id)
    return AgentAction.model_validate(data)


@router.post("/api/roy/agents/{agent_id}/stop", response_model=AgentAction)
async def stop_agent(
    agent_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)
) -> AgentAction:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        await roy_control.stop_agent(session, agent_id)
    return AgentAction(agent_id=str(agent_id), action="stop", paused=False)


@router.post("/api/roy/agents/{agent_id}/restart", response_model=AgentAction)
async def restart_agent(
    agent_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)
) -> AgentAction:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        data = await roy_control.restart_agent(session, agent_id)
    return AgentAction.model_validate(data)


# ---------------------------------------------------------------------------
# Живой лог


def _sse(event: str, payload: dict[str, Any], *, event_id: str | None = None) -> str:
    head = f"id: {event_id}\n" if event_id else ""
    return f"{head}event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _cursor_number(value: str | None) -> int:
    if value is None:
        return 0
    try:
        number = int(value)
    except ValueError:
        raise SwarmError(ErrorCode.validation_error) from None
    return max(0, number)


@router.get("/api/roy/events")
async def roy_events(
    request: Request,
    agent_id: uuid.UUID | None = None,
    since: str | None = None,
    last_event_id: str | None = Header(default=None),
    auth: AuthContext = Depends(authenticate),
) -> StreamingResponse:
    """SSE: события `roy_agent_events` (волна 1) или строки лога выбранного агента.

    Курсор — `Last-Event-ID`/`since`: id события либо байтовое смещение лога.
    Медленный клиент получает кадр-снимок и переподключается сам (решение 97).
    """
    owner_of(auth)
    sm = sessionmaker_of(request)
    cursor = _cursor_number(since if since is not None else last_event_id)
    poll = float(getattr(request.app.state, "roy_stream_poll", _STREAM_POLL))

    async def agent_stream() -> Any:
        offset = cursor
        first = True
        last_beat = time.monotonic()
        while True:
            if await request.is_disconnected():
                return
            async with transaction(sm) as session:
                entry = next(
                    (
                        a
                        for a in await roy_control.list_agents(session)
                        if a["agent_id"] == str(agent_id)
                    ),
                    None,
                )
            if entry is None:
                yield _sse("roy.unavailable", {"reason": "агент не найден"})
                return
            path = roy_control.agent_log_path(entry)
            if path is None:
                yield _sse(
                    "log.missing", {"agent_id": str(agent_id), "path": entry.get("log_path")}
                )
            else:
                lines, offset, reset = await asyncio.to_thread(
                    roy_control.read_log_chunk, path, offset
                )
                if first or reset:
                    first = False
                    yield _sse(
                        "snapshot",
                        {
                            "agent_id": str(agent_id),
                            "lines": lines,
                            "offset": offset,
                            "truncated": len(lines) >= 500,
                        },
                        event_id=str(offset),
                    )
                elif lines:
                    yield _sse(
                        "log",
                        {"agent_id": str(agent_id), "lines": lines, "offset": offset},
                        event_id=str(offset),
                    )
            if time.monotonic() - last_beat >= _HEARTBEAT_SECONDS:
                last_beat = time.monotonic()
                yield ": heartbeat\n\n"
            await asyncio.sleep(poll)

    async def events_stream() -> Any:
        event_id = cursor
        last_beat = time.monotonic()
        while True:
            if await request.is_disconnected():
                return
            async with transaction(sm) as session:
                if not await roy_control._has_table(session, "roy_agent_events"):  # noqa: SLF001
                    yield _sse(
                        "roy.unavailable",
                        {"reason": "таблица roy_agent_events появится с миграцией волны 1"},
                    )
                    return
                rows = (
                    await session.execute(
                        text(
                            """
SELECT event_id, job_id, node_id, kind, payload, at
FROM roy_agent_events WHERE event_id > :cursor
ORDER BY event_id ASC LIMIT 200
"""
                        ),
                        {"cursor": event_id},
                    )
                ).all()
            for row in rows:
                event_id = int(row.event_id)
                yield _sse(
                    "roy.event",
                    {
                        "event_id": event_id,
                        "job_id": None if row.job_id is None else str(row.job_id),
                        "node_id": None if row.node_id is None else str(row.node_id),
                        "kind": row.kind,
                        "payload": row.payload,
                        "at": row.at.isoformat() if isinstance(row.at, datetime) else row.at,
                    },
                    event_id=str(event_id),
                )
            if not rows:
                if time.monotonic() - last_beat >= _HEARTBEAT_SECONDS:
                    last_beat = time.monotonic()
                    yield ": heartbeat\n\n"
                await asyncio.sleep(poll)

    generator = agent_stream() if agent_id is not None else events_stream()
    return StreamingResponse(
        generator,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
