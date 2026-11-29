"""HTTP-поверхность ядра `roy_control` (волна 1).

Владелец: узлы, задачи, отмена/retry, STOP ALL, аудит и SSE-поток событий.
Узел: claim/heartbeat/complete/fail/events/metrics по `Authorization: Bearer <node-token>`.

Маршруты подключаются в `api/app.py` строкой из REPORT.md: файл `api/app.py` не правится
этим агентом (правило волны), потому что он общий.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext, bearer_token
from swarmdeck.api.commanding import read_body
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.roy_control import audit, nodes, queue
from swarmdeck.roy_control import events as roy_events
from swarmdeck.services import operations, roy_budget, roy_economy
from swarmdeck.services.artifacts import ArtifactStorage, find_artifact_by_digest, put_artifact
from swarmdeck.wire.enums import OperationKind, OperationSafety
from swarmdeck.wire.errors import ErrorCode, SwarmError

router = APIRouter(prefix="/api/roy")

SSE_POLL_SECONDS = 1.0
SSE_HEARTBEAT_SECONDS = 15.0
SSE_PAGE = 200


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _NodeCreate(_Strict):
    name: str = Field(min_length=1, max_length=nodes.MAX_NAME)
    host: str = Field(default="", max_length=nodes.MAX_HOST)
    api_base: str = Field(default="", max_length=nodes.MAX_API)
    roles: list[str] = Field(default_factory=lambda: ["swarmdeck"], max_length=16)
    max_agents: int = Field(default=1, ge=1, le=64)
    max_light_agents: int = Field(default=0, ge=0, le=queue.MAX_LIGHT_SLOTS)
    enabled: bool = True


class _NodeRotate(_Strict):
    pass


class _NodeDraining(_Strict):
    draining: bool = True


class _JobCreate(_Strict):
    prompt: str = Field(min_length=1, max_length=queue.MAX_PROMPT)
    title: str = Field(default="", max_length=queue.MAX_TITLE)
    zone: str = Field(default="swarmdeck", min_length=1, max_length=queue.MAX_ZONE)
    role: str = Field(default="coder", min_length=1, max_length=queue.MAX_ROLE)
    runtime: Literal["process", "in-process"] = "process"
    model: str | None = Field(default=None, max_length=128)
    bridge: str | None = Field(default=None, max_length=128)
    budget_limit: Decimal | None = Field(default=None, ge=0)
    requires: dict[str, Any] = Field(default_factory=dict)
    node_pin: uuid.UUID | None = None
    capabilities: list[str] = Field(default_factory=list, max_length=32)
    depends_on: list[uuid.UUID] = Field(default_factory=list, max_length=50)
    idempotency_key: str | None = Field(default=None, max_length=queue.MAX_IDEMPOTENCY)
    priority: int = Field(default=0, ge=-1000, le=1000)
    params: dict[str, Any] = Field(default_factory=dict)


class _Metrics(_Strict):
    load1: float = Field(default=0.0, ge=0)
    load5: float = Field(default=0.0, ge=0)
    ram_free_mb: int = Field(default=0, ge=0)
    ram_total_mb: int = Field(default=0, ge=0)
    disk_free_gb: float = Field(default=0.0, ge=0)
    agents_running: int = Field(default=0, ge=0)
    agents_max: int = Field(default=0, ge=0)


class _Claim(_Metrics):
    free_ram_mb: int | None = Field(default=None, ge=0)
    free_cpu: float | None = Field(default=None, ge=0)
    capabilities: list[str] = Field(default_factory=list, max_length=32)
    # Плотный режим: declaration лёгких слотов узла (сохраняется в реестре) и фильтр
    # рантайма — воркер просит только лёгкие, когда тяжёлые слоты заняты.
    light_slots: int | None = Field(default=None, ge=0, le=queue.MAX_LIGHT_SLOTS)
    runtime: Literal["process", "in-process"] | None = None


class _Heartbeat(_Strict):
    lease_epoch: int | None = Field(default=None, ge=0)


class _Complete(_Strict):
    state: Literal["done", "failed"] = "done"
    lease_epoch: int = Field(ge=0)
    stop_epoch: int | None = Field(default=None, ge=0)
    result: dict[str, Any] = Field(default_factory=dict)


class _Report(_Strict):
    lease_epoch: int = Field(ge=0)
    content: str = Field(min_length=1, max_length=2 * 1024 * 1024)
    operation_id: uuid.UUID | None = None


class _Events(_Strict):
    lines: list[str] = Field(default_factory=list, max_length=roy_events.MAX_BATCH)
    offset: int = Field(default=0, ge=0)


class _StopAll(_Strict):
    node_id: uuid.UUID | None = None


class _BudgetCheck(_Strict):
    additional_usd: Decimal = Field(default=Decimal(0), ge=0)


class _UsageRecord(_Strict):
    event_key: str = Field(min_length=1, max_length=roy_economy.MAX_EVENT_KEY)
    source: str = Field(default="opencode", min_length=1, max_length=64)
    model: str | None = Field(default=None, max_length=200)
    agent: str | None = Field(default=None, max_length=200)
    tokens_in: int = Field(default=0, ge=0)
    tokens_out: int = Field(default=0, ge=0)
    cache_read: int = Field(default=0, ge=0)
    cost_usd: Decimal | None = Field(default=None, ge=0)
    observed_at: datetime | None = None
    # Режим «мышления» вызова (`--variant`); старый воркер его не шлёт — колонка останется пустой.
    reasoning: str | None = Field(default=None, max_length=64)


class _UsageReport(_Strict):
    records: list[_UsageRecord] = Field(default_factory=list, max_length=10_000)


class _ModelPrice(_Strict):
    model: str = Field(min_length=1, max_length=200)
    input_usd_per_mtok: Decimal = Field(ge=0)
    output_usd_per_mtok: Decimal = Field(ge=0)


async def _body[M: BaseModel](request: Request, model: type[M], *, optional: bool = False) -> M | None:
    raw = await read_body(request)
    if optional and not raw:
        return None
    try:
        return model.model_validate_json(raw)
    except ValidationError:
        raise SwarmError(ErrorCode.validation_error) from None


async def _report_artifact(
    session: AsyncSession,
    request: Request,
    *,
    job_id: uuid.UUID,
    node: nodes.NodeContext,
    lease_epoch: int,
    content: str,
    stop_epoch: int | None = None,
    standalone: bool = False,
    operation_id: uuid.UUID | None = None,
) -> str:
    """Сохраняет REPORT.md артефактом, привязанным к задаче; lease проверяется под блокировкой строки.

    Fencing: проверка владельца/epoch и запись артефакта защищены одной блокировкой `tasks` —
    reap/claim/complete не могут сменить владельца между проверкой и записью. После терминального
    состояния новый отчёт не пишется; байт-в-байт повтор того же отчёта возвращает сохранённый
    артефакт (идемпотентный повтор complete после потерянного ответа).
    """
    storage = getattr(request.app.state, "artifact_storage", None)
    if not isinstance(storage, ArtifactStorage):
        raise SwarmError(ErrorCode.dependency_unavailable)
    if operation_id is not None:
        # Lock order: system control before task, then operation/attempt.
        await operations._share_system(session)
    task, spec = await queue.lock_worker_result(
        session, job_id=job_id, node_id=node.node_id, lease_epoch=lease_epoch,
        stop_epoch=stop_epoch, owner_first=standalone,
    )
    payload = content.encode("utf-8")
    owner_id = spec.owner_id or task.created_by
    digest = f"sha256:{hashlib.sha256(payload).hexdigest()}"
    if task.state not in (*queue.ACTIVE_STATES, "done"):
        raise SwarmError(ErrorCode.stale_run)
    existing = await find_artifact_by_digest(
        session, owner_id=owner_id, content_digest=digest, task_id=job_id
    )
    if task.state == "done" and existing is None:
        raise SwarmError(ErrorCode.stale_run)

    prepared = None
    if operation_id is not None:
        prepared = await operations.prepare(
            session, kind=OperationKind.tool_call, safety=OperationSafety.remote_idempotent,
            logical_action_key=f"roy.report:{operation_id}", arguments_hash=digest, task_id=job_id,
        )
        if not prepared.created:
            if existing is None or str(prepared.operation.result_artifact_id) != existing.artifact_id:
                raise SwarmError(ErrorCode.state_conflict)
            return existing.artifact_id
        if task.state == "done":
            # Only read-only replay is allowed after completion, not recording a new operation.
            raise SwarmError(ErrorCode.stale_run)
        await operations.dispatch(
            session, prepared.attempt.attempt_id, expected_revision=prepared.operation.revision,
        )

    artifact = existing
    if artifact is None:
        artifact = await put_artifact(
            session,
            storage,
            owner_id=owner_id,
            created_by=task.created_by or owner_id,
            task_id=job_id,
            content=payload,
            mime_type="text/markdown",
            join_transaction=True,
        )
    if prepared is not None:
        await operations.finalize_success(
            session, prepared.attempt.attempt_id, result_artifact_id=uuid.UUID(artifact.artifact_id),
        )
    return artifact.artifact_id


async def _node_of(request: Request) -> nodes.NodeContext:
    token = bearer_token(request)
    async with transaction(sessionmaker_of(request)) as session:
        return await nodes.authenticate(session, token)


def _envelope(**values: Any) -> dict[str, Any]:
    return {"schema_version": "0.2", **values}


@router.post("/nodes", status_code=201)
async def create_node(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    body = await _body(request, _NodeCreate)
    async with transaction(sessionmaker_of(request)) as session:
        node, token = await nodes.register(
            session,
            name=body.name,
            host=body.host,
            api_base=body.api_base,
            roles=body.roles,
            max_agents=body.max_agents,
            max_light_agents=body.max_light_agents,
            enabled=body.enabled,
            owner_id=owner,
        )
        await audit.append(
            session,
            actor_kind="owner",
            actor_id=owner,
            action="roy.node.created",
            target=node["node_id"],
            payload={"name": node["name"], "roles": node["roles"]},
        )
    return _envelope(node=node, node_token=token)


@router.post("/nodes/{node_id}/rotate-token")
async def rotate_node_token(
    request: Request, node_id: uuid.UUID, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        node, token = await nodes.rotate_token(session, node_id)
        await audit.append(
            session,
            actor_kind="owner",
            actor_id=owner,
            action="roy.node.token_rotated",
            target=str(node_id),
        )
    return _envelope(node=node, node_token=token)


@router.post("/nodes/{node_id}/draining")
async def set_node_draining(
    request: Request, node_id: uuid.UUID, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    owner = owner_of(auth)
    body = await _body(request, _NodeDraining)
    async with transaction(sessionmaker_of(request)) as session:
        node = await nodes.set_draining(session, node_id, body.draining)
        await audit.append(
            session,
            actor_kind="owner",
            actor_id=owner,
            action="roy.node.draining",
            target=str(node_id),
            payload={"draining": node["draining"]},
        )
    return _envelope(node=node)


@router.post("/jobs", status_code=201, operation_id="roy_core_create_job")
async def create_job(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    body = await _body(request, _JobCreate)
    async with transaction(sessionmaker_of(request)) as session:
        job = await queue.enqueue(
            session,
            prompt=body.prompt,
            title=body.title,
            zone=body.zone,
            role=body.role,
            runtime=body.runtime,
            model=body.model,
            bridge=body.bridge,
            budget_limit=body.budget_limit,
            requires=body.requires,
            node_pin=body.node_pin,
            capabilities=body.capabilities,
            depends_on=body.depends_on,
            idempotency_key=body.idempotency_key,
            priority=body.priority,
            owner_id=owner,
            params=body.params,
        )
        await audit.append(
            session,
            actor_kind="owner",
            actor_id=owner,
            action="roy.job.enqueued",
            target=job["job_id"],
            payload={"zone": job["zone"], "priority": job["priority"], "replayed": job["replayed"]},
        )
    return _envelope(job=job)


@router.get("/jobs")
async def list_jobs(
    request: Request,
    state: str | None = None,
    zone: str | None = None,
    node_id: uuid.UUID | None = None,
    limit: int = 100,
    auth: AuthContext = Depends(authenticate),
) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        explain_for = None
        if node_id is not None:
            explain_for = await nodes.get(session, node_id)
        items = await queue.list_jobs(
            session,
            state=state,
            zone=zone,
            node_id=node_id,
            limit=limit,
            explain_for=explain_for,
        )
        return _envelope(items=items)


@router.get("/jobs/{job_id}")
async def get_job(
    request: Request, job_id: uuid.UUID, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return _envelope(job=await queue.get_job(session, job_id))


@router.post("/jobs/{job_id}/cancel", operation_id="roy_core_cancel_job")
async def cancel_job(
    request: Request, job_id: uuid.UUID, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        job = await queue.cancel(session, job_id=job_id, reason="owner_cancel")
        await audit.append(
            session,
            actor_kind="owner",
            actor_id=owner,
            action="roy.job.cancelled",
            target=str(job_id),
        )
    return _envelope(job=job)


@router.post("/jobs/{job_id}/retry", operation_id="roy_core_retry_job")
async def retry_job(
    request: Request, job_id: uuid.UUID, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        job = await queue.retry(session, job_id=job_id)
        await audit.append(
            session,
            actor_kind="owner",
            actor_id=owner,
            action="roy.job.retried",
            target=str(job_id),
        )
    return _envelope(job=job)


@router.get("/jobs/{job_id}/budget")
async def job_budget(
    request: Request, job_id: uuid.UUID, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        job = await queue.get_job(session, job_id)
        if job.get("owner_id") not in (None, str(owner)):
            raise SwarmError(ErrorCode.forbidden)
        state = await roy_budget.job_budget(session, job_id)
    return _envelope(budget=state.as_dict())


@router.post("/jobs/{job_id}/budget/check")
async def check_job_budget(
    request: Request, job_id: uuid.UUID, node: nodes.NodeContext = Depends(_node_of)
) -> dict[str, Any]:
    body = await _body(request, _BudgetCheck, optional=True)
    additional = Decimal(0) if body is None else body.additional_usd
    async with transaction(sessionmaker_of(request)) as session:
        job = await queue.get_job(session, job_id)
        if job.get("node_id") not in (None, str(node.node_id)):
            raise SwarmError(ErrorCode.forbidden)
        budget = await roy_budget.check_before_launch(session, job_id, additional_usd=additional)
    return _envelope(**budget)


@router.post("/jobs/{job_id}/usage")
async def report_job_usage(
    request: Request, job_id: uuid.UUID, node: nodes.NodeContext = Depends(_node_of)
) -> dict[str, Any]:
    body = await _body(request, _UsageReport)
    async with transaction(sessionmaker_of(request)) as session:
        job = await queue.get_job(session, job_id)
        if job.get("node_id") not in (None, str(node.node_id)):
            raise SwarmError(ErrorCode.forbidden)
        owner_id = uuid.UUID(job["owner_id"]) if job.get("owner_id") else None
        wave_id = uuid.UUID(job["wave_id"]) if job.get("wave_id") else None
        records = [
            roy_economy.TokenRecord(
                source=item.source,
                event_key=item.event_key,
                tokens_in=item.tokens_in,
                tokens_out=item.tokens_out,
                observed_at=item.observed_at or datetime.now(UTC),
                job_id=job_id,
                wave_id=wave_id,
                owner_id=owner_id,
                agent=item.agent,
                model=item.model,
                cache_read=item.cache_read,
                cost_usd=item.cost_usd,
                reasoning=item.reasoning,
            )
            for item in body.records
        ]
        # Цена владельца/OpenRouter заполняет только пропуски; неизвестная остаётся None.
        overrides = roy_budget.load_price_overrides()
        overrides.update(await roy_budget.price_overrides_from_db(session))
        priced = roy_budget.apply_pricing(records, overrides)
        inserted = await roy_economy.record_usage(session, priced)
        summary = roy_economy.totals(priced).as_dict()
    return _envelope(inserted=inserted, totals=summary)


@router.post("/budget/prices")
async def set_model_price(
    request: Request, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    owner = owner_of(auth)
    body = await _body(request, _ModelPrice)
    async with transaction(sessionmaker_of(request)) as session:
        price = await roy_budget.set_model_price(
            session,
            model=body.model,
            input_usd_per_mtok=body.input_usd_per_mtok,
            output_usd_per_mtok=body.output_usd_per_mtok,
            updated_by=owner,
        )
        await audit.append(
            session,
            actor_kind="owner",
            actor_id=owner,
            action="roy.budget.price_set",
            target=price["model"],
            payload={
                "input_usd_per_mtok": price["input_usd_per_mtok"],
                "output_usd_per_mtok": price["output_usd_per_mtok"],
            },
        )
    return _envelope(price=price)


@router.post("/stop-all")
async def stop_all(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    body = await _body(request, _StopAll, optional=True)
    node_id = None if body is None else body.node_id
    async with transaction(sessionmaker_of(request)) as session:
        cancelled = await queue.stop_all(session, node_id=node_id)
        await audit.append(
            session,
            actor_kind="owner",
            actor_id=owner,
            action="roy.stop_all",
            target="" if node_id is None else str(node_id),
            payload={"cancelled": cancelled},
        )
    return _envelope(cancelled=cancelled)


@router.get("/audit")
async def audit_log(
    request: Request, limit: int = 100, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return _envelope(items=await audit.list_entries(session, limit=limit))


@router.get("/audit/verify")
async def audit_verify(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return _envelope(chain=await audit.verify(session))


# ---- поверхность узла (node-token) -----------------------------------------------------------


@router.post("/claim")
async def claim_job(
    request: Request, node: nodes.NodeContext = Depends(_node_of)
) -> Response:
    body = await _body(request, _Claim, optional=True)
    metrics = (
        body.model_dump(exclude={"free_cpu", "free_ram_mb", "capabilities", "light_slots", "runtime"})
        if body is not None
        else {}
    )
    capacity = body.model_dump() if body is not None else {}
    runtime = None if body is None else body.runtime
    async with transaction(sessionmaker_of(request)) as session:
        await nodes.record_metrics(session, node_id=node.node_id, **metrics)
        result = await queue.claim(session, node_id=node.node_id, capacity=capacity, runtime=runtime)
    if result.job is None:
        return Response(status_code=204, headers={"X-Roy-Reason": result.reason})
    return JSONResponse(_envelope(job=result.job, reason=result.reason), status_code=200)


@router.post("/metrics")
async def post_metrics(
    request: Request, node: nodes.NodeContext = Depends(_node_of)
) -> dict[str, Any]:
    body = await _body(request, _Metrics)
    async with transaction(sessionmaker_of(request)) as session:
        node_view = await nodes.record_metrics(session, node_id=node.node_id, **body.model_dump())
    return _envelope(node=node_view)


@router.post("/nodes/{node_id}/fail")
async def node_failure(
    request: Request, node_id: uuid.UUID, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return _envelope(node=await nodes.mark_failure(session, node_id))


@router.post("/jobs/{job_id}/heartbeat")
async def heartbeat_job(
    request: Request, job_id: uuid.UUID, node: nodes.NodeContext = Depends(_node_of)
) -> dict[str, Any]:
    body = await _body(request, _Heartbeat, optional=True)
    async with transaction(sessionmaker_of(request)) as session:
        job = await queue.heartbeat(
            session,
            job_id=job_id,
            node_id=node.node_id,
            lease_epoch=None if body is None else body.lease_epoch,
        )
    return _envelope(job=job)


@router.post("/jobs/{job_id}/report")
async def upload_report(
    request: Request, job_id: uuid.UUID, node: nodes.NodeContext = Depends(_node_of)
) -> dict[str, Any]:
    raw = await read_body(request, limit=2 * 1024 * 1024)
    try:
        body = _Report.model_validate_json(raw)
    except ValidationError:
        raise SwarmError(ErrorCode.validation_error) from None
    async with transaction(sessionmaker_of(request)) as session:
        artifact_id = await _report_artifact(
            session, request, job_id=job_id, node=node, lease_epoch=body.lease_epoch,
            content=body.content, standalone=True, operation_id=body.operation_id,
        )
    return _envelope(artifact_id=artifact_id)


@router.post("/jobs/{job_id}/complete")
async def complete_job(
    request: Request, job_id: uuid.UUID, node: nodes.NodeContext = Depends(_node_of)
) -> dict[str, Any]:
    body = await _body(request, _Complete)
    result = dict(body.result)
    report = result.pop("report_markdown", None)
    async with transaction(sessionmaker_of(request)) as session:
        if body.state == "done" and "artifact_id" not in result and isinstance(report, str) and report:
            result["artifact_id"] = await _report_artifact(
                session, request, job_id=job_id, node=node, lease_epoch=body.lease_epoch,
                content=report, stop_epoch=body.stop_epoch,
            )
        job = await queue.complete(
            session,
            job_id=job_id,
            node_id=node.node_id,
            lease_epoch=body.lease_epoch,
            state=body.state,
            result=result,
            stop_epoch=body.stop_epoch,
        )
    return _envelope(job=job)


@router.post("/jobs/{job_id}/fail")
async def fail_job(
    request: Request, job_id: uuid.UUID, node: nodes.NodeContext = Depends(_node_of)
) -> dict[str, Any]:
    body = await _body(request, _Complete)
    async with transaction(sessionmaker_of(request)) as session:
        job = await queue.complete(
            session,
            job_id=job_id,
            node_id=node.node_id,
            lease_epoch=body.lease_epoch,
            state="failed",
            result=body.result,
            stop_epoch=body.stop_epoch,
        )
    return _envelope(job=job)


@router.post("/jobs/{job_id}/events")
async def ingest_events(
    request: Request, job_id: uuid.UUID, node: nodes.NodeContext = Depends(_node_of)
) -> dict[str, Any]:
    body = await _body(request, _Events)
    async with transaction(sessionmaker_of(request)) as session:
        inserted = await roy_events.ingest_lines(
            session,
            job_id=job_id,
            node_id=node.node_id,
            lines=body.lines,
            offset=body.offset,
        )
    return _envelope(inserted=inserted, offset=body.offset + len(body.lines))


def _cursor(request: Request, since: int) -> int:
    header = request.headers.get("last-event-id")
    if header:
        try:
            return max(0, int(header))
        except ValueError:
            raise SwarmError(ErrorCode.validation_error) from None
    return max(0, since)


@router.get("/events")
async def stream_events(
    request: Request,
    since: int = 0,
    job_id: uuid.UUID | None = None,
    auth: AuthContext = Depends(authenticate),
) -> StreamingResponse:
    owner_of(auth)
    maker: async_sessionmaker[AsyncSession] = sessionmaker_of(request)
    cursor = _cursor(request, since)

    async def stream():
        nonlocal cursor
        yield ": heartbeat\n\n"
        last_sent = asyncio.get_running_loop().time()
        while True:
            if await request.is_disconnected():
                return
            async with transaction(maker) as session:
                page = await roy_events.list_since(
                    session, after=cursor, job_id=job_id, limit=SSE_PAGE
                )
            for event in page:
                cursor = event["event_id"]
                yield roy_events.format_sse(event)
            now = asyncio.get_running_loop().time()
            if not page and now - last_sent >= SSE_HEARTBEAT_SECONDS:
                yield ": heartbeat\n\n"
                last_sent = now
            if page:
                last_sent = now
                continue
            await asyncio.sleep(SSE_POLL_SECONDS)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
