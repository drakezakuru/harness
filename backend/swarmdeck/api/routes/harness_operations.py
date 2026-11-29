"""Маршруты серверных операций harness (A3): worker, проверочные пресеты, cleanup. Cookie владельца + CSRF, команды C0.

POST принимает команду и отвечает `accepted` (202) — это НЕ завершение; итог и доказательства читаются GET по `operation_id`.
Исключение — cleanup preview: он ничего не меняет и отвечает `completed` с точным набором кандидатов и digest.
Возможность (capability) берётся из `app.state.harness_operations` (исполнитель). Нет возможности — `unsupported_feature`, а не имитация.
"""

from __future__ import annotations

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
from swarmdeck.services import harness_operations, workspace_revisions
from swarmdeck.services.commands import Outcome
from swarmdeck.wire.envelope import parse_command_envelope
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.harness_operations import (
    PRESETS,
    CapabilityView,
    CheckPayload,
    CleanupExecutePayload,
    CleanupPreviewPayload,
    NodeOperationsEnvelope,
    NodeOperationsView,
    OperationEnvelope,
    WorkerPayload,
)

router = APIRouter()
NO_STORE = {"Cache-Control": "no-store"}


def _executor(request: Request) -> harness_operations.OperationsExecutor | None:
    value = getattr(request.app.state, "harness_operations", None)
    return value if isinstance(value, harness_operations.OperationsExecutor) else None


def _node(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise SwarmError(ErrorCode.not_found) from None


async def _command(
    request: Request, auth: AuthContext, node_id: uuid.UUID, kind: str, payload_model, handler_factory, *, expected: bool = False,
    target_id: uuid.UUID | None = None, scope: str | None = None,
) -> JSONResponse:
    envelope = parse_command_envelope(await read_body(request))
    if expected:
        require_revision(envelope)
    else:
        require_create(envelope)
    payload = parse_payload(payload_model, envelope)
    command_id = uuid.UUID(envelope.command_id)

    async def handler(session) -> Outcome:
        return await handler_factory(session, command_id, payload, envelope.expected_revision)

    response = await execute(
        request, auth=auth, command_kind=kind, target_scope=scope or f"harness-node:{node_id}", target_id=target_id,
        envelope=envelope, payload=payload, handler=handler, ok_status=200)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/api/harness/servers/{server_id}/operations", response_model=NodeOperationsEnvelope)
async def node_operations(server_id: str, request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    """Раздельные источники готовности: наблюдаемое состояние службы, возможности пресетов и cleanup. measured_at — момент этого опроса."""
    owner, node_id = owner_of(auth), _node(server_id)
    async with transaction(sessionmaker_of(request)) as session:
        await workspace_revisions._owned_node(session, owner, node_id)
    executor = _executor(request)
    worker = await (executor.observe_worker(node_id) if executor is not None else _no_worker())
    checks = CapabilityView(supported=bool(executor and executor.supports_checks),
                            reason=None if executor and executor.supports_checks else "no_runs_dir")
    cleanup = CapabilityView(supported=executor is not None, reason=None if executor is not None else "no_executor")
    async with transaction(sessionmaker_of(request)) as session:
        measured = harness_operations.wire_now(await harness_operations.db_clock(session))
    view = NodeOperationsView(server_id=str(node_id), measured_at=measured, worker=worker, checks=checks,
                              presets=list(PRESETS) if checks.supported else [], cleanup=cleanup)
    return JSONResponse(NodeOperationsEnvelope(data=view).model_dump(mode="json"), headers=NO_STORE)


async def _no_worker():
    from swarmdeck.wire.harness_operations import WorkerStatus

    return WorkerStatus(supported=False, state="unavailable", observed_at=None, detail="no_executor")


@router.post("/api/harness/servers/{server_id}/worker")
async def worker_command(server_id: str, request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner, node_id = owner_of(auth), _node(server_id)
    executor = _executor(request)
    supported = bool(executor and executor.supports_worker(node_id))

    async def run(session, command_id, payload, _expected) -> Outcome:
        return await harness_operations.submit_worker(
            session, owner_id=owner, node_id=node_id, command_id=command_id, payload=payload, supported=supported)

    return await _command(request, auth, node_id, "harness.worker", WorkerPayload, run)


@router.post("/api/harness/servers/{server_id}/checks")
async def check_command(server_id: str, request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner, node_id = owner_of(auth), _node(server_id)
    executor = _executor(request)
    supported = bool(executor and executor.supports_checks)

    async def run(session, command_id, payload, _expected) -> Outcome:
        return await harness_operations.submit_check(
            session, owner_id=owner, node_id=node_id, command_id=command_id, payload=payload, supported=supported)

    return await _command(request, auth, node_id, "harness.check", CheckPayload, run)


@router.post("/api/harness/servers/{server_id}/cleanup/preview")
async def cleanup_preview(server_id: str, request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner, node_id = owner_of(auth), _node(server_id)
    executor = _executor(request)
    supported = executor is not None
    envelope = parse_command_envelope(await read_body(request))
    require_create(envelope)
    payload = parse_payload(CleanupPreviewPayload, envelope)
    command_id = uuid.UUID(envelope.command_id)
    state: dict = {}

    async def run(session) -> Outcome:
        if not supported:
            raise SwarmError(ErrorCode.unsupported_feature)
        if "plan" not in state:  # повтор по квитанции сюда не доходит; новый набор считается один раз вне транзакции
            raise SwarmError(ErrorCode.dependency_unavailable)
        return await harness_operations.submit_cleanup_preview(session, plan=state["plan"], command_id=command_id, supported=supported)

    if supported:
        from swarmdeck.services.commands import lookup_command

        async with transaction(sessionmaker_of(request)) as session:
            known = await lookup_command(session, principal_id=auth.principal_id, command_kind="harness.cleanup.preview",
                                         target_scope=f"harness-node:{node_id}", command_id=command_id)
        if known is None:
            assert executor is not None
            state["plan"] = await harness_operations.plan_cleanup(
                sessionmaker_of(request), executor.store, owner_id=owner, node_id=node_id, keep=payload.keep)
        else:
            state["plan"] = None
    if state.get("plan") is None and supported:
        async def replay_only(session) -> Outcome:
            raise SwarmError(ErrorCode.state_conflict)
        handler = replay_only
    else:
        handler = run
    response = await execute(
        request, auth=auth, command_kind="harness.cleanup.preview", target_scope=f"harness-node:{node_id}", target_id=None,
        envelope=envelope, payload=payload, handler=handler, ok_status=200)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/api/harness/operations/{operation_id}/cleanup")
async def cleanup_execute(operation_id: str, request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    """Исполнить РОВНО preview `operation_id` (expected_revision — его ревизия, payload.preview_digest — его digest)."""
    owner, preview_id = owner_of(auth), _node(operation_id)
    supported = _executor(request) is not None

    async def run(session, command_id, payload, expected) -> Outcome:
        return await harness_operations.submit_cleanup_execute(
            session, owner_id=owner, preview_id=preview_id, command_id=command_id, expected_revision=expected,
            preview_digest=payload.preview_digest, supported=supported)

    return await _command(request, auth, preview_id, "harness.cleanup.execute", CleanupExecutePayload, run, expected=True,
                          target_id=preview_id, scope=f"harness-operation:{preview_id}")


@router.get("/api/harness/operations/{operation_id}", response_model=OperationEnvelope)
async def get_operation(operation_id: str, request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner, op_id = owner_of(auth), _node(operation_id)
    async with transaction(sessionmaker_of(request)) as session:
        row = await harness_operations.get_operation(session, owner_id=owner, operation_id=op_id)
        view = harness_operations.operation_view(row)
    return JSONResponse(OperationEnvelope(data=view).model_dump(mode="json"), headers=NO_STORE)
