"""Маршруты владельца для задач (Wire v0.2, transport): создать, прочитать, пауза, возобновить, отмена, повтор."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, model_serializer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import (
    execute,
    parse_payload,
    read_envelope,
    require_create,
    require_revision,
    task_outcome,
)
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task
from swarmdeck.services import delegate_safety, harness_context, preemption, reviews, tasks
from swarmdeck.services.commands import Outcome
from swarmdeck.wire.c02_commands import (
    AnswerPayload,
    CancelPayload,
    CreateTaskPayload,
    EmptyPayload,
    PausePayload,
    ResumePayload,
)
from swarmdeck.wire.c02_task import TaskResult, TaskSnapshot
from swarmdeck.wire.enums import TaskState
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import rev_to_int

router = APIRouter()
GOAL_PREVIEW_CHARS = 200


class OwnerTask(TaskSnapshot):
    """Снимок задачи в ответе владельцу: Wire C02 плюс начало цели. Без неё задачи в списке различаются только хэшем
    (в плане панели там «заголовок»). Контракт Wire C02 не меняется: поле живёт только в HTTP-ответе владельца."""

    goal_preview: str | None = None
    # Серверный контекст harness-задачи для переподключения клиентов; у остальных задач ключа в ответе нет.
    harness_v1: dict[str, str] | None = None

    @model_serializer(mode="wrap")
    def _omit_empty_harness(self, handler):
        data = handler(self)
        if data.get("harness_v1") is None:
            data.pop("harness_v1", None)
        return data


_HARNESS_KEYS = ("execution", "server_id", "chat_session_id", "workspace_revision")


def harness_view(params: Any) -> dict[str, str] | None:
    """Только четыре серверно записанных поля; повреждённый или чужой namespace не отдаётся."""
    if not isinstance(params, dict) or not isinstance(params.get("harness_v1"), dict):
        return None
    context = params["harness_v1"]
    if not all(isinstance(context.get(key), str) for key in _HARNESS_KEYS):
        return None
    return {key: context[key] for key in _HARNESS_KEYS}


def goal_preview(goal: str) -> str:
    one_line = " ".join(goal.split())
    return one_line if len(one_line) <= GOAL_PREVIEW_CHARS else one_line[: GOAL_PREVIEW_CHARS - 1].rstrip() + "…"


async def with_goals(session: AsyncSession, snapshots: list[TaskSnapshot]) -> list[OwnerTask]:
    ids = [uuid.UUID(s.task_id) for s in snapshots]
    rows = {row.id: row for row in (await session.execute(
        select(Task.id, Task.goal, Task.params).where(Task.id.in_(ids)))).all()} if ids else {}
    return [
        OwnerTask(
            **s.model_dump(),
            goal_preview=None if uuid.UUID(s.task_id) not in rows else goal_preview(rows[uuid.UUID(s.task_id)].goal),
            harness_v1=None if uuid.UUID(s.task_id) not in rows else harness_view(rows[uuid.UUID(s.task_id)].params),
        )
        for s in snapshots
    ]


class TaskEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"] = "0.2"
    data: OwnerTask


class TaskResultEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"] = "0.2"
    data: TaskResult | None


class TaskPageEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"] = "0.2"
    items: list[OwnerTask]
    next_cursor: str | None


def owner_of(auth: AuthContext) -> uuid.UUID:
    if not auth.is_owner or auth.owner_id is None:
        raise SwarmError(ErrorCode.forbidden)
    return auth.owner_id


@router.post("/api/tasks")
async def create_task(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner = owner_of(auth)
    envelope = await read_envelope(request)
    require_create(envelope)
    payload = parse_payload(CreateTaskPayload, envelope)
    role: str = payload.role
    router = getattr(request.app.state, "role_router", None)
    if payload.execution == "default" and role == "auto" and router is not None:
        try:  # JEV выбирает роль до транзакции: повтор команды отдаётся из журнала и роль не пересчитывает
            role = (await asyncio.wait_for(router(payload.goal), timeout=5.0)) or role
        except Exception:  # noqa: BLE001 — выбор роли необязателен: останется «auto» → исследователь
            role = payload.role

    async def handler(session) -> Outcome:
        snapshot = await tasks.create_task(
            session,
            goal=payload.goal,
            created_by=owner,
            role=role,
            important=payload.important,
            input_artifact_ids=payload.input_artifact_ids,
            template_id=payload.template_id,
            template_revision=(
                None if payload.template_revision is None else rev_to_int(payload.template_revision)
            ),
            correlation_id=request.state.correlation_id,
            execution=payload.execution, server_id=payload.server_id,
            chat_session_id=payload.chat_session_id, workspace_revision=payload.workspace_revision,
        )
        return task_outcome(snapshot)

    return await execute(
        request, auth=auth, command_kind="task.create", target_scope="tasks", target_id=None,
        envelope=envelope, payload=payload, handler=handler, ok_status=201,
    )


@router.get("/api/tasks", response_model=TaskPageEnvelope)
async def list_tasks(
    request: Request,
    state: TaskState | None = None,
    root_task_id: uuid.UUID | None = None,
    cursor: str | None = None,
    limit: int = 100,
    auth: AuthContext = Depends(authenticate),
) -> TaskPageEnvelope:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        page = await tasks.list_task_snapshots(
            session, state=state, root_task_id=root_task_id, cursor=cursor, limit=limit, owner_id=owner_of(auth)
        )
        items = await with_goals(session, page.items)
    return TaskPageEnvelope(items=items, next_cursor=page.next_cursor)


class OwnerAskItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    role: str
    state: str
    revision: str
    goal_preview: str
    question_id: str
    question: str
    choices: list[dict[str, str]]
    updated_at: str


class OwnerAskListEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"] = "0.2"
    items: list[OwnerAskItem]


# До /api/tasks/{task_id}: иначе "asks" съедается path-параметром.
@router.get("/api/tasks/asks", response_model=OwnerAskListEnvelope)
async def list_task_asks(request: Request, auth: AuthContext = Depends(authenticate)) -> OwnerAskListEnvelope:
    """Все открытые вопросы агентов владельцу одним списком (экран «Вопросы» в панели)."""
    owner_id = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        items = await tasks.list_owner_questions(session, owner_id=owner_id)
    return OwnerAskListEnvelope(items=[OwnerAskItem(**item) for item in items])


@router.get("/api/tasks/{task_id}", response_model=TaskEnvelope)
async def get_task(
    task_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)
) -> TaskEnvelope:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        snapshot = await tasks.get_task_snapshot(session, task_id, owner_id=owner_of(auth))
        (owner_view,) = await with_goals(session, [snapshot])
    return TaskEnvelope(data=owner_view)


@router.get("/api/tasks/{task_id}/result", response_model=TaskResultEnvelope)
async def get_task_result(
    task_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)
) -> TaskResultEnvelope:
    """Итог задачи (резюме, ограничения, артефакты) — `null`, пока задача не завершена."""
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        await tasks.require_owner(session, task_id, owner_of(auth))
        result = await tasks.get_task_result(session, task_id)
    return TaskResultEnvelope(data=result)


class OwnerQuestionEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"] = "0.2"
    data: dict | None


@router.get("/api/tasks/{task_id}/question", response_model=OwnerQuestionEnvelope)
async def get_task_question(
    task_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)
) -> OwnerQuestionEnvelope:
    """Вопрос агента владельцу (текст, варианты) — `null`, если задача ничего не спрашивает."""
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        await tasks.require_owner(session, task_id, owner_of(auth))
        return OwnerQuestionEnvelope(data=await tasks.get_owner_question(session, task_id))


@router.get("/api/tasks/{task_id}/review", response_model=OwnerQuestionEnvelope)
async def get_task_review(
    task_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)
) -> OwnerQuestionEnvelope:
    """Вердикт ревьюера по отчёту задачи (`null`, если ревью не было)."""
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        await tasks.require_owner(session, task_id, owner_of(auth))
        return OwnerQuestionEnvelope(data=await reviews.review_view(session, task_id))


@router.post("/api/tasks/{task_id}/run-now")
async def run_task_now(
    task_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)
) -> JSONResponse:
    """«Запустить сейчас» (ORCH-04, proposed): метка порядка; место освобождает лидер оркестратора в своём проходе."""
    owner_of(auth)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(EmptyPayload, envelope)

    async def handler(session) -> Outcome:
        snapshot = await preemption.request_run_now(
            session, task_id, expected_revision=revision, correlation_id=request.state.correlation_id
        )
        return task_outcome(snapshot)

    return await execute(
        request, auth=auth, command_kind="task.run_now", target_scope=f"task:{task_id}",
        target_id=task_id, envelope=envelope, payload=payload, handler=handler,
    )


@router.post("/api/tasks/{task_id}/pause")
async def pause_task(
    task_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)
) -> JSONResponse:
    owner_of(auth)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(PausePayload, envelope)

    async def handler(session) -> Outcome:
        paused = await tasks.pause_task(
            session, task_id, expected_revision=revision, reason=payload.reason,
            correlation_id=request.state.correlation_id,
        )
        return task_outcome(paused.task, result=paused)

    return await execute(
        request, auth=auth, command_kind="task.pause", target_scope=f"task:{task_id}",
        target_id=task_id, envelope=envelope, payload=payload, handler=handler,
    )


@router.post("/api/tasks/{task_id}/resume")
async def resume_task(
    task_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)
) -> JSONResponse:
    owner_of(auth)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(ResumePayload, envelope)

    async def handler(session) -> Outcome:
        snapshot = await tasks.resume_task(
            session, task_id, expected_revision=revision, hold_id=payload.hold_id,
            correlation_id=request.state.correlation_id,
        )
        return task_outcome(snapshot)

    return await execute(
        request, auth=auth, command_kind="task.resume", target_scope=f"task:{task_id}",
        target_id=task_id, envelope=envelope, payload=payload, handler=handler,
    )


@router.post("/api/tasks/{task_id}/cancel")
async def cancel_task(
    task_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)
) -> JSONResponse:
    owner = owner_of(auth)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(CancelPayload, envelope)

    async def handler(session) -> Outcome:
        task = await tasks.require_owner(session, task_id, owner)
        if harness_context.is_harness(task.params):
            await delegate_safety.stop_subtree(
                session, owner_id=owner, root_task_id=task_id,
                request_id=uuid.UUID(envelope.command_id), expected_revision=revision,
                correlation_id=request.state.correlation_id,
            )
            return task_outcome(await tasks.get_task_snapshot(session, task_id))
        snapshot = await tasks.cancel_task(
            session, task_id, expected_revision=revision, subtree=payload.subtree,
            correlation_id=request.state.correlation_id,
        )
        return task_outcome(snapshot)

    return await execute(
        request, auth=auth, command_kind="task.cancel", target_scope=f"task:{task_id}",
        target_id=task_id, envelope=envelope, payload=payload, handler=handler,
    )


@router.post("/api/tasks/{task_id}/retry")
async def retry_task(
    task_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)
) -> JSONResponse:
    owner_of(auth)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(EmptyPayload, envelope)

    async def handler(session) -> Outcome:
        snapshot = await tasks.retry_task(
            session, task_id, expected_revision=revision, correlation_id=request.state.correlation_id
        )
        return task_outcome(snapshot)

    return await execute(
        request, auth=auth, command_kind="task.retry", target_scope=f"task:{task_id}",
        target_id=task_id, envelope=envelope, payload=payload, handler=handler, ok_status=201,
    )


@router.post("/api/tasks/{task_id}/answer")
async def answer_task(
    task_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)
) -> JSONResponse:
    owner = owner_of(auth)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(AnswerPayload, envelope)

    async def handler(session) -> Outcome:
        snapshot = await tasks.answer_owner(
            session, task_id, expected_revision=revision, question_id=payload.question_id,
            choice_id=payload.choice_id, text=payload.text,
            correlation_id=request.state.correlation_id,
            actor_id=owner, by="owner",
        )
        return task_outcome(snapshot)

    return await execute(
        request, auth=auth, command_kind="task.answer", target_scope=f"task:{task_id}",
        target_id=task_id, envelope=envelope, payload=payload, handler=handler,
    )
