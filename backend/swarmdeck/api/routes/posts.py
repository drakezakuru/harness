"""Владелец: черновики постов канала (Telegram HTML). Одобрение не отправляет сообщений."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from swarmdeck import telegram_html as th
from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import post_angle
from swarmdeck.services import posts as service
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_validation

router = APIRouter()


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateIn(_In):
    html: str | None = Field(default=None, max_length=20000)
    structure: dict[str, Any] | None = None
    title: str = Field(default="", max_length=200)
    channel_ref: uuid.UUID | None = None


class EditIn(_In):
    html: str = Field(max_length=20000)
    title: str | None = Field(default=None, max_length=200)
    expected_revision: int = Field(ge=1)


class RevisionIn(_In):
    expected_revision: int = Field(ge=1)


class RejectIn(RevisionIn):
    reason: str | None = Field(default=None, max_length=500)


class ValidateIn(_In):
    html: str = Field(max_length=20000)
    caption: bool = False


class AngleIn(_In):
    competitor: str = Field(min_length=1, max_length=100)
    remote_id: str = Field(default="manual", min_length=1, max_length=100)
    body: str = Field(min_length=1, max_length=3000)
    published_at: str | None = Field(default=None, max_length=40)
    metrics: dict[str, float | int] | None = None


class AngleSweepIn(_In):
    limit: int = Field(default=3, ge=1, le=10)


def _sending(request: Request) -> bool:
    worker = getattr(request.app.state, "telegram_worker", None)
    return bool(worker and worker.config.external_sending)


def _out(request: Request, data):
    return {"schema_version": "0.2", "data": data}


async def _body[M: BaseModel](request: Request, model: type[M]) -> M:
    """Тело читается после проверки владельца: иначе не-владелец получает 422 раньше 401/403."""
    try:
        return model.model_validate(await request.json())
    except ValueError as exc:  # ValidationError и битый JSON
        if isinstance(exc, ValidationError):
            raise error_from_validation(exc) from exc
        raise SwarmError(ErrorCode.validation_error, "тело запроса — не JSON") from exc


@router.get("/api/posts")
async def list_posts(request: Request, status: str | None = None, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        rows = await service.list_for(session, owner, status)
        items = [service.view(r, sending_enabled=_sending(request)) for r in rows]
    return _out(request, {"items": items, "sending_enabled": _sending(request)})


@router.post("/api/posts/validate")
async def validate_html(request: Request, auth: AuthContext = Depends(authenticate)):
    owner_of(auth)
    body = await _body(request, ValidateIn)
    res = th.check(body.html, caption=body.caption)
    return _out(request, {"ok": res.ok, "errors": res.errors, "visible_length": res.visible_length, "limit": res.limit})


@router.post("/api/posts", status_code=201)
async def create_post(request: Request, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    body = await _body(request, CreateIn)
    if (body.html is None) == (body.structure is None):
        raise SwarmError(ErrorCode.validation_error, "нужен ровно один из html или structure")
    try:
        html = body.html if body.html is not None else th.post_from_dict(body.structure or {})
    except th.HtmlError as exc:
        raise SwarmError(ErrorCode.validation_error, "; ".join(exc.errors)[:1000]) from exc
    async with transaction(sessionmaker_of(request)) as session:
        row = await service.create(session, owner, html=html, title=body.title, channel_ref=body.channel_ref)
        data = service.view(row, sending_enabled=_sending(request))
    return _out(request, data)


@router.get("/api/posts/{post_id}")
async def get_post(post_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        data = service.view(await service.get(session, owner, post_id), sending_enabled=_sending(request))
    return _out(request, data)


@router.patch("/api/posts/{post_id}")
async def edit_post(post_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    body = await _body(request, EditIn)
    async with transaction(sessionmaker_of(request)) as session:
        row = await service.edit(
            session, owner, post_id, html=body.html, title=body.title, expected_revision=body.expected_revision
        )
        data = service.view(row, sending_enabled=_sending(request))
    return _out(request, data)


@router.post("/api/posts/{post_id}/approve")
async def approve_post(post_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    body = await _body(request, RevisionIn)
    sending = _sending(request)
    async with transaction(sessionmaker_of(request)) as session:
        row = await service.approve(
            session, owner, post_id, expected_revision=body.expected_revision, sending_enabled=sending
        )
        data = service.view(row, sending_enabled=sending)
    return _out(request, data)


@router.post("/api/posts/{post_id}/reject")
async def reject_post(post_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    body = await _body(request, RejectIn)
    async with transaction(sessionmaker_of(request)) as session:
        row = await service.reject(
            session, owner, post_id, expected_revision=body.expected_revision, reason=body.reason
        )
        data = service.view(row, sending_enabled=_sending(request))
    return _out(request, data)


@router.post("/api/posts/angle", status_code=201)
async def create_angle_post(request: Request, auth: AuthContext = Depends(authenticate)):
    """Создать черновик «угол конкурента» из конкретного поста (с генерацией через модель Главного или каркас)."""
    owner = owner_of(auth)
    body = await _body(request, AngleIn)
    chat = getattr(request.app.state, "conductor_chat", None)
    try:
        async with transaction(sessionmaker_of(request)) as session:
            row = await post_angle.generate_draft(
                session, owner, body.model_dump(), chat=chat
            )
            data = service.view(row, sending_enabled=_sending(request))
    except ValueError as exc:
        raise SwarmError(ErrorCode.validation_error, str(exc)) from exc
    return _out(request, data)


@router.post("/api/posts/angle-sweep")
async def sweep_angle_posts(request: Request, auth: AuthContext = Depends(authenticate)):
    """Автоматически разобрать свежие посты из включённых источников в черновики с конкурентным углом."""
    owner = owner_of(auth)
    raw = await request.body()
    limit = (await _body(request, AngleSweepIn)).limit if raw else 3
    chat = getattr(request.app.state, "conductor_chat", None)
    async with transaction(sessionmaker_of(request)) as session:
        stats = await post_angle.sweep_competitor_angles(session, owner, chat=chat, limit=limit)
    return _out(request, stats)
