"""Маршруты агента (Wire v0.2, transport /agent/*): вход только по run-токену, права — по lease.

task_id и run_id берутся из аутентифицированного lease, а не из тела. Каждая команда ещё раз проверяется
сервисом в своей транзакции (отмена между проверкой и действием не оживляет запуск).
"""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from swarmdeck.api.app import identify_agent, sessionmaker_of
from swarmdeck.api.auth import AuthContext, bearer_token
from swarmdeck.api.commanding import (
    execute,
    parse_payload,
    read_body,
    read_envelope,
    require_revision,
    task_outcome,
)
from swarmdeck.core.db import transaction
from swarmdeck.services import leases, tasks
from swarmdeck.services.commands import Outcome
from swarmdeck.wire.c02_commands import (
    AskPayload,
    FinishPayload,
    HeartbeatBody,
    SpawnPayload,
    WaitChildrenPayload,
)
from swarmdeck.wire.canonical import strict_json_loads
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_validation

router = APIRouter()


def _run_scope(auth: AuthContext) -> tuple[uuid.UUID, uuid.UUID]:
    if auth.run_id is None or auth.task_id is None:
        raise SwarmError(ErrorCode.forbidden)
    return auth.run_id, auth.task_id


@router.post("/agent/heartbeat")
async def heartbeat(request: Request) -> JSONResponse:
    """Продление lease; первый heartbeat переводит starting → running. Квитанции команд нет."""
    token = bearer_token(request)
    try:
        HeartbeatBody.model_validate(strict_json_loads(await read_body(request)))
    except ValueError as exc:  # включает ValidationError
        if hasattr(exc, "errors"):
            raise error_from_validation(exc) from exc  # type: ignore[arg-type]
        raise SwarmError(ErrorCode.validation_error) from exc
    async with transaction(sessionmaker_of(request)) as session:
        beat = await leases.heartbeat(session, token)
    return JSONResponse({"schema_version": "0.2", **beat.model_dump(mode="json")})


@router.post("/agent/spawn")
async def spawn(request: Request, auth: AuthContext = Depends(identify_agent)) -> JSONResponse:
    run_id, task_id = _run_scope(auth)
    token = bearer_token(request)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(SpawnPayload, envelope)

    async def handler(session) -> Outcome:
        result = await tasks.spawn_child(
            session, task_id, run_id=run_id, run_token=token, expected_revision=revision,
            child_request_id=payload.child_request_id, role=payload.role, goal=payload.goal,
            input_artifact_ids=payload.input_artifact_ids,
            correlation_id=request.state.correlation_id,
        )
        return task_outcome(result.child_task, result=result)

    return await execute(
        request, auth=auth, command_kind="agent.spawn", target_scope=f"run:{run_id}",
        target_id=task_id, envelope=envelope, payload=payload, handler=handler, ok_status=201,
    )


@router.post("/agent/wait-children")
async def wait_children(
    request: Request, auth: AuthContext = Depends(identify_agent)
) -> JSONResponse:
    run_id, task_id = _run_scope(auth)
    token = bearer_token(request)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(WaitChildrenPayload, envelope)

    async def handler(session) -> Outcome:
        snapshot = await tasks.wait_for_children(
            session, task_id, run_id=run_id, run_token=token, expected_revision=revision,
            child_task_ids=payload.child_task_ids, completion_policy=payload.completion_policy,
            checkpoint_artifact_id=payload.checkpoint_artifact_id,
            correlation_id=request.state.correlation_id,
        )
        return task_outcome(snapshot)

    return await execute(
        request, auth=auth, command_kind="agent.wait_children", target_scope=f"run:{run_id}",
        target_id=task_id, envelope=envelope, payload=payload, handler=handler,
    )


@router.post("/agent/ask")
async def ask(request: Request, auth: AuthContext = Depends(identify_agent)) -> JSONResponse:
    run_id, task_id = _run_scope(auth)
    token = bearer_token(request)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(AskPayload, envelope)

    async def handler(session) -> Outcome:
        snapshot = await tasks.ask_owner(
            session, task_id, run_id=run_id, run_token=token, expected_revision=revision,
            question=payload.question,
            choices=[{"choice_id": c.choice_id, "label": c.label} for c in payload.choices],
            checkpoint_artifact_id=payload.checkpoint_artifact_id,
            correlation_id=request.state.correlation_id,
        )
        return task_outcome(snapshot)

    return await execute(
        request, auth=auth, command_kind="agent.ask", target_scope=f"run:{run_id}",
        target_id=task_id, envelope=envelope, payload=payload, handler=handler,
    )


@router.post("/agent/finish")
async def finish(request: Request, auth: AuthContext = Depends(identify_agent)) -> JSONResponse:
    run_id, task_id = _run_scope(auth)
    token = bearer_token(request)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(FinishPayload, envelope)
    outcome: Literal["completed", "partial", "failed"] = payload.outcome

    async def handler(session) -> Outcome:
        snapshot = await tasks.finish_task(
            session, task_id, run_id=run_id, run_token=token, expected_revision=revision,
            outcome=outcome, summary=payload.summary,
            # у payload нет отдельной причины: для failed причиной служит summary (Wire C02)
            reason=payload.summary if outcome == "failed" else None,
            limitations=payload.limitations, artifact_ids=payload.artifact_ids,
            test_result_ids=payload.test_result_ids, correlation_id=request.state.correlation_id,
        )
        return task_outcome(snapshot)

    return await execute(
        request, auth=auth, command_kind="agent.finish", target_scope=f"run:{run_id}",
        target_id=task_id, envelope=envelope, payload=payload, handler=handler,
    )

