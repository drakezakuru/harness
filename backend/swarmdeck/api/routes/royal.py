"""idealswarm: чат с Главным, план роя, сухой прогон, запуск, шаблоны, сводка. Доступ — по сессии панели."""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import text

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import command_response, read_body
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import (
    chat_history,
    claim_pipeline,
    conductor,
    conductor_bridge,
    delegate_safety,
    frames,
    harness_context,
    harness_control,
    harness_events,
    hermes_delivery,
    project_snapshots,
    projects,
    quarantine,
    roy_chat,
    roy_operation_receipts,
    royal_extras,
    scout,
    session_guard,
    steering,
    swarm_ops,
    tasks,
    token_stats,
)
from swarmdeck.services import (
    task_stream as task_journal_stream,
)
from swarmdeck.wire.c02_commands import EmptyPayload
from swarmdeck.wire.chat_history import (
    ArchiveFilter,
    MessagePage,
    SessionPage,
    SessionUpdate,
    SessionView,
)
from swarmdeck.wire.enums import TERMINAL_TASK_STATES
from swarmdeck.wire.errors import ErrorCode, SwarmError

router = APIRouter(prefix="/api/v1/royal")


class _Text(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(max_length=8000)
    confirm_mode: str | None = None


class _Goal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    goal: str = Field(max_length=32 * 1024)


class _Title(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(default="", max_length=200)


async def _body[M: BaseModel](request: Request, model: type[M], *, optional: bool = False) -> M | None:
    """Тело читается после проверки владельца: чужой принципал получает отказ, а не 422."""
    raw = await read_body(request)
    if optional and not raw:
        return None
    try:
        return model.model_validate_json(raw)
    except ValidationError:
        raise SwarmError(ErrorCode.validation_error) from None


def _chat(request: Request) -> conductor.ChatFn:
    chat = getattr(request.app.state, "conductor_chat", None)
    if chat is None:
        raise SwarmError(ErrorCode.authority_unavailable)
    return chat


@router.post("/sessions")
async def create_session(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    body = await _body(request, _Title, optional=True)
    async with transaction(sessionmaker_of(request)) as s:
        return await conductor.create_session(s, owner, "" if body is None else body.title)


@router.get("/sessions", response_model=SessionPage)
async def sessions(
    request: Request, limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = None, archive: ArchiveFilter = "active",
    auth: AuthContext = Depends(authenticate),
) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return await chat_history.list_sessions(s, owner, limit=limit, cursor=cursor, archive=archive)


@router.patch("/sessions/{session_id}", response_model=SessionView)
async def update_session(request: Request, session_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        await chat_history.require_session(s, owner, session_id)
        body = await _body(request, SessionUpdate)
        if body.mode == "full_access":
            ctx = await projects.session_context(s, session_id)
            if ctx["mode"] != "full_access" and ctx["workdir"]:
                # Снапшот до включения полного доступа: не удался — режим не меняем.
                await asyncio.to_thread(
                    project_snapshots.snapshot_before_full_access,
                    ctx["workdir"],
                    project_id=uuid.UUID(ctx["project_id"]) if ctx["project_id"] else None,
                )
        return await chat_history.update_session(s, owner, session_id, title=body.title, archived=body.archived, mode=body.mode)


class _PermissionDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: str


@router.get("/sessions/{session_id}/permissions")
async def session_permissions(request: Request, session_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        await chat_history.require_session(s, owner, session_id)
        return {"items": await session_guard.pending(s, session_id)}


@router.post("/sessions/{session_id}/permissions/{request_id}")
async def decide_session_permission(
    request: Request, session_id: uuid.UUID, request_id: uuid.UUID,
    auth: AuthContext = Depends(authenticate),
) -> dict[str, Any]:
    owner = owner_of(auth)
    body = await _body(request, _PermissionDecision)
    async with transaction(sessionmaker_of(request)) as s:
        await chat_history.require_session(s, owner, session_id)
        found = (await s.execute(
            text("SELECT 1 FROM session_permission_requests WHERE id = :i AND session_id = :s"),
            {"i": request_id, "s": session_id},
        )).one_or_none()
        if found is None:
            raise SwarmError(ErrorCode.not_found)
        return await session_guard.decide(s, request_id, decision=body.decision, actor_id=owner)


@router.get("/sessions/{session_id}/messages", response_model=MessagePage)
async def messages(
    request: Request, session_id: uuid.UUID, limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = None, auth: AuthContext = Depends(authenticate),
) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return await conductor.messages_page(s, owner, session_id, limit=limit, cursor=cursor)


@router.post("/sessions/{session_id}/messages")
async def post_message(request: Request, session_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        await chat_history.require_session(s, owner, session_id)
    body = await _body(request, _Text)
    chat = _chat(request)
    mode = body.confirm_mode or roy_chat.read_mode(getattr(request.app.state, "roy_chat_policy_file", None))
    async with transaction(sessionmaker_of(request)) as s:
        result = await conductor.post_message(
            s, chat, owner, session_id, body.text, confirm_mode=mode
        )
    # JEV вызывается после коммита: сеть не держит блокировку БД. Критичный вопрос уходит в Telegram
    # через существующий канал тревог; сбой классификатора чат не ломает.
    if result.get("plan") is None and roy_chat.is_question(result.get("reply", "")):
        jev = getattr(request.app.state, "jev", None)
        classifier = getattr(request.app.state, "roy_chat_classifier", None)
        if classifier is None and jev is not None:
            async def classifier(text: str, _jev=jev) -> str | None:
                return await _jev.choice(text, roy_chat.CLASSIFY_QUESTION, roy_chat.CLASSIFY_CRITERIA)
        verdict = await roy_chat.classify_question(result.get("reply", ""), classify=classifier)
        result["question"] = verdict
        if verdict["critical"]:
            async with transaction(sessionmaker_of(request)) as s:
                created = await roy_chat.notify_critical_question(s, session_id, result.get("reply", ""))
            result["question"]["telegram_alert"] = created
    return result


class _ChatCommand(_Text):
    command_id: uuid.UUID


@router.post("/sessions/{session_id}/commands")
async def post_chat_command(request: Request, session_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    from swarmdeck.services import conductor_commands

    owner = owner_of(auth)
    sm = sessionmaker_of(request)
    async with transaction(sm) as session:
        await chat_history.require_session(session, owner, session_id)
    body = await _body(request, _ChatCommand)
    # Freeze a mode, not a mutable policy read on each replay.
    return await conductor_commands.execute(
        sm, getattr(request.app.state, "conductor_prepared", None), owner=owner,
        session_id=session_id, command_id=body.command_id, text=body.text,
        confirm_mode=body.confirm_mode or "always",
    )


@router.get("/sessions/{session_id}/commands/{command_id}")
async def get_chat_command(request: Request, session_id: uuid.UUID, command_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    from swarmdeck.services import conductor_commands

    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return await conductor_commands.get(session, owner, session_id, command_id)


@router.get("/sessions/{session_id}/chat-capabilities")
async def chat_capabilities(request: Request, session_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    from sqlalchemy import text

    from swarmdeck.services import conductor_capabilities

    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request), isolation_level="REPEATABLE READ") as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        return await conductor_capabilities.snapshot(
            session, owner, session_id, getattr(request.app.state, "conductor_prepared", None),
        )


@router.post("/sessions/{session_id}/commands/{command_id}/materialize")
async def materialize_chat_command(request: Request, session_id: uuid.UUID, command_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    from swarmdeck.services import conductor_commands

    owner = owner_of(auth)
    return await conductor_commands.materialize(sessionmaker_of(request), owner, session_id, command_id)


@router.post("/sessions/{session_id}/clear")
async def clear(request: Request, session_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return await conductor.clear_session(s, owner, session_id)


@router.post("/plans/{plan_id}/dry-run")
async def dry_run(request: Request, plan_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return await conductor.dry_run(s, plan_id, owner=owner)


@router.post("/plans/{plan_id}/launch")
async def launch(request: Request, plan_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return await conductor.launch_plan(s, owner, plan_id)


@router.post("/plans/{plan_id}/reject")
async def reject(request: Request, plan_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return await conductor.reject_plan(s, plan_id, owner=owner)


@router.post("/plans/{plan_id}/save-template")
async def save_template(request: Request, plan_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return await conductor.save_template(s, plan_id, owner=owner)


@router.get("/templates")
async def templates(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return {"templates": await conductor.list_templates(s)}


@router.post("/templates/{template_id}/launch")
async def launch_template(request: Request, template_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return await conductor.launch_template(s, owner, template_id)


@router.post("/quick-start")
async def quick_start(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    body = await _body(request, _Goal)
    async with transaction(sessionmaker_of(request)) as s:
        return await conductor.quick_start(s, owner, body.goal)


@router.get("/summary")
async def summary(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return await conductor.swarm_summary(s)


@router.get("/quarantine")
async def quarantine_list(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return {"items": await quarantine.list_open(s)}


@router.get("/alerts/delivery")
async def alerts_delivery(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    """L9: состояния доставки тревог роя — pending/attempting/delivered/failed, маркер дубля, причина сбоя."""
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return {"alerts": await hermes_delivery.overview(s)}


@router.post("/quarantine/sweep")
async def quarantine_sweep(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return await quarantine.sweep(s, getattr(request.app.state, "conductor_chat", None), owner)


@router.post("/quarantine/{quarantine_id}/dismiss")
async def quarantine_dismiss(request: Request, quarantine_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return await quarantine.dismiss(s, quarantine_id)


class _Steer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(max_length=steering.MAX_TEXT)
    kind: str = "steer"
    override_id: uuid.UUID | None = None  # необязательный ключ идемпотентности клиента (повтор с тем же телом — та же запись)


@router.post("/tasks/{task_id}/steer")
async def steer_task(request: Request, task_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    body = await _body(request, _Steer)
    async with transaction(sessionmaker_of(request)) as s:
        task = await tasks.require_owner(s, task_id, owner)
        if harness_context.is_harness(task.params):
            deliveries = await delegate_safety.steer_subtree(
                s, owner_id=owner, root_task_id=task_id, kind=body.kind, text=body.text, override_id=body.override_id,
            )
            first = next((d for d in deliveries if d.override_id is not None), None)
            if first is not None:
                items = await steering.list_for_task(s, first.task_id)
                item = next(item for item in items if item["override_id"] == str(first.override_id))
                return {k: item[k] for k in ("override_id", "kind", "pending")}
        return await steering.add(s, task_id, body.kind, body.text, owner_id=owner, override_id=body.override_id)


@router.get("/tasks/{task_id}/steer")
async def steer_list(request: Request, task_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return {"items": await steering.list_for_task(s, task_id, owner_id=owner_of(auth))}


class _FindingTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: str = "researcher"


@router.post("/findings/{finding_id}/task")
async def finding_task(request: Request, finding_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    envelope, body = roy_operation_receipts.parse_request(
        await read_body(request), _FindingTask, path_field="finding_id", optional=True,
    )
    async with transaction(sessionmaker_of(request)) as s:
        if envelope is None:
            return await royal_extras.finding_to_task(s, owner, finding_id, body.role)
        result = await roy_operation_receipts.dispatch(
            s, owner_id=owner, command_id=uuid.UUID(envelope.command_id), action="finding.task",
            payload={**envelope.payload, "finding_id": str(finding_id)},
            correlation_id=uuid.UUID(request.state.correlation_id),
        )
    return command_response(result, 200)


@router.get("/refusals")
async def refusals(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    path = getattr(request.app.state, "ramzes_log", None)
    return royal_extras.refusal_summary(Path(path)) if path is not None else royal_extras.refusal_summary(Path("/nonexistent"))


@router.get("/sessions/{session_id}/export")
async def export_session(request: Request, session_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> PlainTextResponse:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        await chat_history.require_session(s, owner, session_id)
        text = await royal_extras.export_session(s, session_id)
    return PlainTextResponse(text, media_type="text/markdown; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="session-{session_id}.md"'})


@router.get("/sessions/{session_id}/export.md")
async def export_session_md(request: Request, session_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> PlainTextResponse:
    """Волна 4: явный Markdown-экспорт (старый `/export` остаётся для совместимости)."""
    return await export_session(request, session_id, auth)


@router.get("/sessions/{session_id}/export.json")
async def export_session_json(request: Request, session_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    """Волна 4: экспорт истории чата в JSON — сообщения и планы со шагами."""
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        await chat_history.require_session(s, owner, session_id)
        data = await roy_chat.export_session_json(s, session_id)
    return data


class _Mode(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: str
    command_id: str | None = Field(default=None, max_length=36)
    expected_revision: str | None = Field(default=None, max_length=19)


@router.get("/chat/policy")
async def chat_policy(request: Request, command_id: uuid.UUID | None = None,
                      auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    """Effective/configured modes and revision; optional owner-bound command receipt.

    A missing receipt is unresolved, NOT proof that a delayed PUT was rejected.
    """
    owner = owner_of(auth)
    path = getattr(request.app.state, "roy_chat_policy_file", None)
    return await asyncio.to_thread(roy_chat.read_policy, path, actor=str(owner),
                                   command_id=str(command_id) if command_id is not None else None)


@router.put("/chat/policy", openapi_extra={"requestBody": {"required": True, "content": {
    "application/json": {"schema": _Mode.model_json_schema()},
}}})
async def set_chat_policy(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    """Legacy {mode}, or {mode,command_id,expected_revision} for CAS/reconciliation.

    Environment authority rejects fresh writes. Replays return the original receipt
    separately from the CURRENT effective snapshot; no value-only confirmation.
    """
    owner = owner_of(auth)
    body = await _body(request, _Mode)
    path = getattr(request.app.state, "roy_chat_policy_file", None)
    return await asyncio.to_thread(roy_chat.write_policy, body.mode, path, actor=str(owner),
                                   command_id=body.command_id, expected_revision=body.expected_revision)


class _Question(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(max_length=8000)


@router.post("/chat/classify")
async def classify_question(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    """Классификатор уточняющего вопроса: критичный решает владелец, рутинный — Главный."""
    owner_of(auth)
    body = await _body(request, _Question)
    jev = getattr(request.app.state, "jev", None)
    classifier = getattr(request.app.state, "roy_chat_classifier", None)
    if classifier is None and jev is not None:
        async def classifier(text: str, _jev=jev) -> str | None:
            return await _jev.choice(text, roy_chat.CLASSIFY_QUESTION, roy_chat.CLASSIFY_CRITERIA)
    return await roy_chat.classify_question(body.text, classify=classifier)


# ---- B2/B4/B5/B6/B9/B11 и волны 5–7 ---------------------------------------------------------------------

STREAM_POLL = 1.0
STREAM_MAX_TICKS = 1800  # поток живёт не дольше ~30 минут; панель переподключается сама


class _RoleLaunch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    goal: str = Field(max_length=32 * 1024)
    important: bool = False


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str = Field(max_length=120)


class _Need(BaseModel):
    model_config = ConfigDict(extra="forbid")
    need: str = Field(max_length=2000)
    base_role: str = "researcher"


@router.get("/tasks/{task_id}/tree")
async def task_tree(request: Request, task_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        await tasks.require_owner(s, task_id, owner_of(auth))
        return await swarm_ops.task_tree(s, task_id)


@router.get("/roles")
async def roles(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return {"roles": await swarm_ops.role_catalog(s)}


@router.post("/roles/{role}/launch")
async def role_launch(request: Request, role: str, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    envelope, body = roy_operation_receipts.parse_request(
        await read_body(request), _RoleLaunch, path_field="role",
    )
    async with transaction(sessionmaker_of(request)) as s:
        if envelope is None:
            return await swarm_ops.launch_role(s, owner, role, body.goal, body.important)
        result = await roy_operation_receipts.dispatch(
            s, owner_id=owner, command_id=uuid.UUID(envelope.command_id), action="role.launch",
            payload={**envelope.payload, "role": role},
            correlation_id=uuid.UUID(request.state.correlation_id),
        )
    return command_response(result, 200)


@router.post("/roles/incubate")
async def role_incubate(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    body = await _body(request, _Need)
    chat = _chat(request)
    async with transaction(sessionmaker_of(request)) as s:
        return await swarm_ops.incubate_role(s, chat, body.need, body.base_role)


@router.get("/roles/drafts")
async def role_drafts(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return {"drafts": await swarm_ops.list_role_drafts(s)}


@router.post("/tasks/{task_id}/pause-branch")
async def pause_branch(request: Request, task_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    envelope, _ = roy_operation_receipts.parse_request(
        await read_body(request), EmptyPayload, path_field="task_id", optional=True,
    )
    async with transaction(sessionmaker_of(request)) as s:
        if envelope is None:
            await tasks.require_owner(s, task_id, owner)
            return await swarm_ops.pause_branch(s, task_id)
        result = await roy_operation_receipts.dispatch(
            s, owner_id=owner, command_id=uuid.UUID(envelope.command_id), action="task.pause_branch",
            payload={**envelope.payload, "task_id": str(task_id)},
            correlation_id=uuid.UUID(request.state.correlation_id),
        )
    return command_response(result, 200)


@router.post("/tasks/{task_id}/resume-branch")
async def resume_branch(request: Request, task_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    envelope, _ = roy_operation_receipts.parse_request(
        await read_body(request), EmptyPayload, path_field="task_id", optional=True,
    )
    async with transaction(sessionmaker_of(request)) as s:
        if envelope is None:
            await tasks.require_owner(s, task_id, owner)
            return await swarm_ops.resume_branch(s, task_id)
        result = await roy_operation_receipts.dispatch(
            s, owner_id=owner, command_id=uuid.UUID(envelope.command_id), action="task.resume_branch",
            payload={**envelope.payload, "task_id": str(task_id)},
            correlation_id=uuid.UUID(request.state.correlation_id),
        )
    return command_response(result, 200)


@router.post("/tasks/{task_id}/replay")
async def replay(request: Request, task_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    envelope, body = roy_operation_receipts.parse_request(
        await read_body(request), _Model, path_field="task_id",
    )
    async with transaction(sessionmaker_of(request)) as s:
        if envelope is None:
            task = await tasks.require_owner(s, task_id, owner)
            from swarmdeck.services.harness_context import is_harness
            if is_harness(task.params):
                raise SwarmError(ErrorCode.unsupported_feature)
            return await swarm_ops.replay_task(s, owner, task_id, body.model)
        result = await roy_operation_receipts.dispatch(
            s, owner_id=owner, command_id=uuid.UUID(envelope.command_id), action="task.replay",
            payload={**envelope.payload, "task_id": str(task_id)},
            correlation_id=uuid.UUID(request.state.correlation_id),
        )
    return command_response(result, 200)


@router.post("/plans/{plan_id}/critique")
async def critique(request: Request, plan_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        await chat_history.require_plan(s, owner, plan_id)
        chat = _chat(request)
        return await swarm_ops.critique_plan(s, chat, plan_id)


@router.get("/cases")
async def cases(request: Request, q: str = "", auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return {"cases": await swarm_ops.search_past_cases(s, q)}


@router.get("/findings-duplicates")
async def duplicates(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return {"groups": await swarm_ops.finding_duplicates(s, owner)}


@router.get("/source-ranking")
async def source_ranking(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return {"sources": await swarm_ops.source_ranking(s)}


@router.get("/feed")
async def swarm_feed(request: Request, limit: int = Query(default=50, ge=1, le=500), auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return {"items": await swarm_ops.swarm_feed(s, max(1, min(limit, 200)), owner_id=owner)}


@router.get("/tasks/{task_id}/frames")
async def task_frames(request: Request, task_id: uuid.UUID, cursor: str | None = None,
                      limit: int = Query(default=200, ge=1, le=500),
                      auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        page = await frames.read_page(s, task_id, owner_id=owner, after=cursor, limit=limit)
        return {"frames": page.items, "next_cursor": page.next_cursor, "has_more": page.has_more}


@router.get("/frames/{frame_id}")
async def frame_image(request: Request, frame_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> Response:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        data = await frames.get_frame(s, frame_id, owner_id=owner)
    if data is None:
        raise SwarmError(ErrorCode.not_found)
    return Response(data, media_type="image/webp", headers={"Cache-Control": "private, max-age=3600"})


def _sse(event: str, payload: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _cursor_of(request: Request) -> int | None:
    raw = request.query_params.get("cursor") or request.headers.get("last-event-id")
    if raw is None or raw == "":
        return None
    if not raw.isascii() or not raw.isdigit() or len(raw) > 18:
        raise SwarmError(ErrorCode.validation_error)
    return int(raw)


@router.get("/tasks/{task_id}/events")
async def task_events(request: Request, task_id: uuid.UUID, limit: int = Query(default=200, ge=1, le=harness_events.PAGE_MAX),
                      auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    """Страница событий harness поддерева задачи после курсора: стабильные id, `next_cursor`, водяной знак; устаревший курсор — 410."""
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        page = await harness_events.read(s, owner_id=owner, task_id=task_id, after=_cursor_of(request), limit=limit)
        control = await harness_control.control_view(s, owner_id=owner, task_id=task_id)
    return {"items": page.items, "next_cursor": str(page.next_cursor), "last_cursor": str(page.last_id),
            "low_watermark": str(page.low_watermark), "has_more": page.has_more, **{k: control[k] for k in ("logical", "physical")}}


@router.get("/tasks/{task_id}/control")
async def task_control(request: Request, task_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    """Логическое состояние задачи и физическое состояние запуска — отдельно (cancel меняет первое раньше второго)."""
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return await harness_control.control_view(s, owner_id=owner, task_id=task_id)


@router.get("/tasks/{task_id}/delegation")
async def task_delegation(request: Request, task_id: uuid.UUID, request_id: uuid.UUID | None = None,
                          auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        statuses = await delegate_safety.tree_statuses(s, owner_id=owner, root_task_id=task_id)
        receipts = await delegate_safety.cancel_receipts(s, owner_id=owner, root_task_id=task_id, request_id=request_id)
    return jsonable_encoder({"statuses": statuses, "cancel_receipts": receipts})


@router.get("/tasks/{task_id}/stream")
async def task_stream(request: Request, task_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> StreamingResponse:
    """B2: SSE одной задачи — состояние, журнал и кадры; end после чтения обеих очередей.

    Обычная задача: combined journal/frame cursor в `?cursor=` / `Last-Event-ID` и `id:`; event_id — C20 entry_id,
    session_id/run_id/attempt_no различают попытки и одинаковые seq. Недоступная история — 410 до начала потока.
    Harness-задача: поток по персистентному курсору (`?cursor=` или `Last-Event-ID`, `id:` каждого события), события всех попыток
    и детей; устаревший курсор — 410 до начала потока; поток НЕ закрывается, пока физическое состояние запуска не определено."""
    owner = owner_of(auth)
    sm = sessionmaker_of(request)
    async with transaction(sm) as s:
        first = await tasks.require_owner(s, task_id, owner)
        harness = harness_context.is_harness(first.params)
        if harness:
            cursor = _cursor_of(request)
            await harness_events.read(s, owner_id=owner, task_id=task_id, after=cursor, limit=1)  # устаревший курсор → 410 сейчас
            frame_cursor = None
        else:
            raw_cursor = request.query_params.get("cursor") or request.headers.get("last-event-id") or None
            cursor, frame_cursor = task_journal_stream.split_cursor(raw_cursor)
            await frames.read_page(s, task_id, owner_id=owner, after=frame_cursor, limit=1)
            await task_journal_stream.read(s, owner_id=owner, task_id=task_id, after=cursor, limit=1)
    poll = float(getattr(request.app.state, "stream_poll", STREAM_POLL))

    async def gen():
        last_state: tuple[str, int, str | None] | None = None
        position = cursor
        frame_position = frame_cursor
        yield ": open\n\n"
        for _ in range(STREAM_MAX_TICKS):
            out: list[str] = []
            async with transaction(sm) as s:
                # Acquire the capture commit barrier before state/journal reads.
                # A pending capture may commit its journal entry in the same TX;
                # reading journal first would incorrectly retain caught_up=True.
                if not harness:
                    frame_page = await frames.read_page(s, task_id, owner_id=owner, after=frame_position)
                task = await tasks.require_owner(s, task_id, owner)
                physical = None
                if harness:
                    physical = (await harness_control.control_view(s, owner_id=owner, task_id=task_id))["physical"]
                state = (task.state, task.revision, None if physical is None else physical["state"])
                if state != last_state:
                    last_state = state
                    data = {"state": task.state, "revision": task.revision}
                    if physical is not None:
                        data["physical"] = physical
                    out.append(_sse("state", data))
                caught_up = True
                if harness:
                    while True:
                        page = await harness_events.read(s, owner_id=owner, task_id=task_id, after=position, limit=200)
                        for item in page.items:
                            out.append(f"id: {item['cursor']}\n" + _sse("entry", item))
                        position = page.next_cursor
                        if not page.has_more:
                            break
                else:
                    page = await task_journal_stream.read(s, owner_id=owner, task_id=task_id, after=position, limit=200)
                    for item in page.items:
                        combined = task_journal_stream.combine_cursor(item["cursor"], frame_position)
                        out.append(f"id: {combined}\n" + _sse("entry", {**item, "cursor": combined}))
                    position = page.next_cursor
                    caught_up = not page.has_more
                if harness:
                    frame_page = await frames.read_page(s, task_id, owner_id=owner, after=frame_position)
                for f in frame_page.items:
                    if harness:
                        out.append(_sse("frame", f))
                    else:
                        combined = task_journal_stream.combine_cursor(position, f["cursor"])
                        out.append(f"id: {combined}\n" + _sse("frame", {**f, "cursor": combined}))
                frame_position = frame_page.next_cursor
                caught_up = caught_up and not frame_page.has_more
                done = caught_up and task.state in {x.value for x in TERMINAL_TASK_STATES}
                if harness:
                    # Логическая отмена не конец: ждём, пока физическое состояние определено и все события прочитаны.
                    done = done and physical["state"] in harness_control.SETTLED_PHYSICAL
            for chunk in out:
                yield chunk
            if done:
                yield _sse("end", {"state": last_state[0] if last_state else None})
                return
            if not caught_up:
                # Drain bounded pages immediately; terminal state is not end-of-journal.
                await asyncio.sleep(0)
                continue
            await asyncio.sleep(poll)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


class _Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str


@router.get("/scout")
async def scout_list(request: Request, status: str | None = None, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    if status is not None and status not in scout.STATUSES:
        raise SwarmError(ErrorCode.validation_error)
    async with transaction(sessionmaker_of(request)) as s:
        return {"items": await scout.list_candidates(s, status)}


@router.post("/scout/run")
async def scout_run(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    from swarmdeck.gateway.safe_fetch import SystemResolver
    from swarmdeck.services import feed_readers

    fetch = getattr(request.app.state, "scout_fetch", None) or feed_readers.make_fetcher(SystemResolver())
    async with transaction(sessionmaker_of(request)) as s:
        return await scout.run_scout(s, fetch)


@router.post("/scout/{candidate_id}/decide")
async def scout_decide(request: Request, candidate_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    body = await _body(request, _Decision)
    async with transaction(sessionmaker_of(request)) as s:
        return await scout.decide(s, candidate_id, body.status)


class _ConductorModels(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str | None = None
    fallbacks: list[str] = Field(default_factory=list, max_length=conductor_bridge.MAX_FALLBACK_MODELS)


@router.get("/conductor")
async def conductor_get(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    from dontdo.guards.network import safe_audit_url
    from swarmdeck.services import conductor_model_config

    owner_of(auth)
    info = getattr(request.app.state, "conductor_info", None)
    async with transaction(sessionmaker_of(request)) as s:
        current = await conductor_model_config.snapshot(s)
    # A config read must not issue provider I/O. Only an already cached inventory
    # can be advertised as available; configured references are not inventory proof.
    cached = None if info is None else info.get("available")
    available = [m for m in cached if conductor_bridge.valid_model(m)] if isinstance(cached, list) else []
    return {
        **current,
        "configured": info is not None, "bridge_url": None if info is None else safe_audit_url(info["url"]),
        "default_model": None if info is None else info["default_model"],
        "available": available, "inventory_status": "cached" if isinstance(cached, list) else "unavailable",
        "configured_refs": {"model": current["model"], "fallbacks": current["fallbacks"]},
    }


@router.put("/conductor")
async def conductor_put(request: Request, auth: AuthContext = Depends(authenticate)) -> Response:
    from fastapi.responses import JSONResponse

    from swarmdeck.api.commanding import parse_payload, require_revision
    from swarmdeck.services import conductor_model_config
    from swarmdeck.wire.canonical import strict_json_loads
    from swarmdeck.wire.envelope import parse_command_envelope

    owner_of(auth)
    try:
        raw = strict_json_loads(await read_body(request))
    except ValueError:
        raise SwarmError(ErrorCode.validation_error) from None
    if not isinstance(raw, dict):
        raise SwarmError(ErrorCode.validation_error)
    if {"schema_version", "command_id", "expected_revision", "payload"} & raw.keys():
        envelope = parse_command_envelope(raw)
        revision = require_revision(envelope)
        body = parse_payload(_ConductorModels, envelope)
        async with transaction(sessionmaker_of(request)) as s:
            result = await conductor_model_config.execute(
                s, owner_id=auth.principal_id, command_id=uuid.UUID(envelope.command_id),
                expected_revision=revision, model=body.model, fallbacks=body.fallbacks,
                correlation_id=uuid.UUID(request.state.correlation_id),
            )
        return command_response(result, 200)
    try:
        body = _ConductorModels.model_validate(raw)
    except ValidationError:
        raise SwarmError(ErrorCode.validation_error) from None
    async with transaction(sessionmaker_of(request)) as s:
        chosen, fallbacks = await conductor_bridge.set_settings(s, body.model, body.fallbacks)
    return JSONResponse({"model": chosen, "fallbacks": fallbacks})


@router.get("/tokens")
async def tokens(
    request: Request,
    days: int = 7,
    hours: int = 24,
    utc_offset_minutes: int = 0,
    role: str | None = None,
    model: str | None = None,
    date: str | None = None,
    auth: AuthContext = Depends(authenticate),
) -> dict[str, Any]:
    """Токены по дням, часам, ролям, агентам и моделям — без цен, с фильтрами и КПД находок/источников."""
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return await token_stats.token_report(
            s, days=days, hours=hours, utc_offset_minutes=utc_offset_minutes,
            role=role or None, model=model or None, date=date or None,
        )


@router.get("/tokens/activity")
async def tokens_activity(
    request: Request,
    days: int = 365,
    utc_offset_minutes: int = 0,
    role: str | None = None,
    model: str | None = None,
    auth: AuthContext = Depends(authenticate),
) -> dict[str, Any]:
    """Тепловая карта токенов по дням + показатели (всего, пик, самая длинная сессия, серии активных дней) с фильтром по роли/модели."""
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return await token_stats.activity_report(
            s, days=days, utc_offset_minutes=utc_offset_minutes, role=role or None, model=model or None
        )


@router.get("/calibration")
async def calibration(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    """Калибровка ценника и токен-прогноза ролей по реальной статистике БД."""
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return {"roles": await conductor.role_calibration(s)}


class _ProxyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = Field(max_length=120)
    endpoint: str = Field(max_length=200)
    protocol: str = "http"
    country: str | None = Field(default=None, max_length=2)
    credential_id: uuid.UUID | None = None


class _ProxyToggle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


class _ConsumableIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str = "email"
    label: str = Field(max_length=120)
    identifier: str = Field(max_length=200)
    max_uses: int = 1
    credential_id: uuid.UUID | None = None


@router.get("/proxies")
async def proxies_list(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return {"items": await claim_pipeline.list_proxies(s)}


@router.post("/proxies")
async def proxies_add(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    body = await _body(request, _ProxyIn)
    async with transaction(sessionmaker_of(request)) as s:
        return await claim_pipeline.add_proxy(
            s, label=body.label, endpoint=body.endpoint, protocol=body.protocol,
            country=body.country, credential_id=body.credential_id,
        )


@router.post("/proxies/{proxy_id}/toggle")
async def proxies_toggle(request: Request, proxy_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    body = await _body(request, _ProxyToggle)
    async with transaction(sessionmaker_of(request)) as s:
        return await claim_pipeline.toggle_proxy(s, proxy_id, body.enabled)


@router.post("/proxies/probe")
async def proxies_probe(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    prober = getattr(request.app.state, "proxy_prober", None) or claim_pipeline.default_tcp_probe
    async with transaction(sessionmaker_of(request)) as s:
        return await claim_pipeline.probe_proxies(s, probe=prober)


@router.get("/consumables")
async def consumables_list(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return {"items": await claim_pipeline.list_consumables(s)}


@router.post("/consumables")
async def consumables_add(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    body = await _body(request, _ConsumableIn)
    async with transaction(sessionmaker_of(request)) as s:
        return await claim_pipeline.add_consumable(
            s, kind=body.kind, label=body.label, identifier=body.identifier,
            max_uses=body.max_uses, credential_id=body.credential_id,
        )


@router.get("/claims")
async def claims_list(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return {"items": await claim_pipeline.list_claims(s, owner)}


@router.post("/findings/{finding_id}/claim")
async def finding_claim(request: Request, finding_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return await claim_pipeline.execute_claim(s, owner, finding_id)


@router.post("/claims/sweep")
async def claims_sweep(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as s:
        return await claim_pipeline.auto_claim_sweep(s, owner)
