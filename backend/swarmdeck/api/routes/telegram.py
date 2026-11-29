"""Owner and task-scoped Telegram integration API, using central C05 approvals."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import Field, StrictBool

from swarmdeck.api.app import authenticate, authenticate_agent, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task
from swarmdeck.core.models.telegram import TelegramDraft, TelegramDraftVersion, TelegramReview
from swarmdeck.services import telegram as service
from swarmdeck.wire import telegram as dto
from swarmdeck.wire.errors import ErrorCode, SwarmError


async def require_owner_route(auth: AuthContext = Depends(authenticate)):
    owner_of(auth)


router = APIRouter(dependencies=[Depends(require_owner_route)])
agent_router = APIRouter()


class AuthorInput(dto.DraftInput):
    model: str = Field(min_length=1, max_length=200)
    command_id: uuid.UUID


class ChatReplyInput(dto.ChatInput):
    model: str = Field(min_length=1, max_length=200)
    command_id: uuid.UUID


class ModelReviewInput(dto.RevisionInput):
    model: str = Field(min_length=1, max_length=200)
    command_id: uuid.UUID


class RegistryPatch(dto.RevisionInput):
    enabled: StrictBool | None = None
    settings: dict[str, Any] | None = None


class DiscoverInput(dto.Strict):
    query: str = Field(min_length=1, max_length=200)


@router.get("/api/telegram")
async def snapshot(request: Request, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        data = await service.snapshot(session, owner)
    worker = getattr(request.app.state, "telegram_worker", None)
    data["status"] = {
        "external_sending": bool(worker and worker.config.external_sending),
        "broker_configured": worker is not None,
        "ingestion_configured": getattr(request.app.state, "telegram_ingestion", None) is not None,
        "media_configured": list(getattr(request.app.state, "telegram_media_providers", {})),
        "manual_steps": [
            "Создать бота вручную и вне панели подключить credential_id",
            "Создать канал/группу вручную, назначить права выбранному боту",
            "Подключить owner-operated reader с защищённой ссылкой на сессию",
        ],
    }
    return {"schema_version": "0.2", "data": data}


@router.get("/api/telegram/emoji/{name}")
async def emoji(name: str, auth: AuthContext = Depends(authenticate)):
    from fastapi.responses import Response

    from swarmdeck.services.telegram_emoji import ICONS, preview_sheet, render

    owner_of(auth)
    if name != "preview" and name not in dict(ICONS):
        raise SwarmError(ErrorCode.not_found)
    content = preview_sheet() if name == "preview" else render(name)
    return Response(content, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.post("/api/telegram/registry")
async def register(
    data: dto.RegistryInput, request: Request, auth: AuthContext = Depends(authenticate)
):
    async with transaction(sessionmaker_of(request)) as session:
        row = await service.register(session, owner_of(auth), data)
        return {"data": service.serialize(row)}


@router.patch("/api/telegram/registry/{id}")
async def patch_registry(
    id: uuid.UUID, data: RegistryPatch, request: Request, auth: AuthContext = Depends(authenticate)
):
    async with transaction(sessionmaker_of(request)) as session:
        row = await service.patch_registry(
            session,
            owner_of(auth),
            id,
            data.expected_revision,
            enabled=data.enabled,
            settings=data.settings,
        )
        return {"data": service.serialize(row)}


@router.post("/api/telegram/assignments")
async def assign(
    data: dto.AssignmentInput, request: Request, auth: AuthContext = Depends(authenticate)
):
    async with transaction(sessionmaker_of(request)) as session:
        return {"data": service.serialize(await service.assign(session, owner_of(auth), data))}


@router.post("/api/telegram/assignments/{id}/revoke")
async def revoke(
    id: uuid.UUID,
    data: dto.RevisionInput,
    request: Request,
    auth: AuthContext = Depends(authenticate),
):
    async with transaction(sessionmaker_of(request)) as session:
        return {
            "data": service.serialize(
                await service.revoke_assignment(session, owner_of(auth), id, data.expected_revision)
            )
        }


@router.post("/api/telegram/drafts")
async def draft(data: dto.DraftInput, request: Request, auth: AuthContext = Depends(authenticate)):
    async with transaction(sessionmaker_of(request)) as session:
        return {
            "data": service.serialize(await service.create_draft(session, owner_of(auth), data))
        }


@router.patch("/api/telegram/drafts/{id}")
async def edit_draft(
    id: uuid.UUID, data: dto.DraftEdit, request: Request, auth: AuthContext = Depends(authenticate)
):
    async with transaction(sessionmaker_of(request)) as session:
        return {
            "data": service.serialize(await service.edit_draft(session, owner_of(auth), id, data))
        }


@router.get("/api/telegram/drafts/{id}/history")
async def history(id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    from sqlalchemy import select

    async with transaction(sessionmaker_of(request)) as session:
        await service.owned(session, TelegramDraft, id, owner_of(auth))
        versions = list(
            await session.scalars(
                select(TelegramDraftVersion)
                .where(TelegramDraftVersion.draft_id == id)
                .order_by(TelegramDraftVersion.revision)
            )
        )
        reviews = list(
            await session.scalars(
                select(TelegramReview)
                .where(TelegramReview.draft_id == id)
                .order_by(TelegramReview.created_at)
            )
        )
        return {
            "versions": [service.serialize(v) for v in versions],
            "reviews": [service.serialize(r) for r in reviews],
        }


@router.post("/api/telegram/drafts/{id}/review")
async def review(
    id: uuid.UUID,
    data: dto.ReviewInput,
    request: Request,
    auth: AuthContext = Depends(authenticate),
):
    async with transaction(sessionmaker_of(request)) as session:
        return {
            "data": service.serialize(await service.review_draft(session, owner_of(auth), id, data))
        }


@router.post("/api/telegram/drafts/{id}/preview")
async def preview(
    id: uuid.UUID,
    data: dto.RevisionInput,
    request: Request,
    auth: AuthContext = Depends(authenticate),
):
    async with transaction(sessionmaker_of(request)) as session:
        return {
            "data": service.serialize(
                await service.preview_publish(session, owner_of(auth), id, data.expected_revision)
            )
        }


@router.post("/api/telegram/queue/{id}/confirm")
async def confirm(
    id: uuid.UUID, data: dto.QueueInput, request: Request, auth: AuthContext = Depends(authenticate)
):
    async with transaction(sessionmaker_of(request)) as session:
        return {
            "data": service.serialize(await service.queue_effect(session, owner_of(auth), id, data))
        }


@router.get("/api/telegram/queue/{id}")
async def effect(id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    from swarmdeck.core.models.telegram import TelegramEffect

    async with transaction(sessionmaker_of(request)) as session:
        row = await service.owned(session, TelegramEffect, id, owner_of(auth))
        return {"data": service.serialize(row)}


@router.post("/api/telegram/attachments")
async def attachment(
    data: dto.AttachmentInput, request: Request, auth: AuthContext = Depends(authenticate)
):
    from swarmdeck.services import telegram_effects

    async with transaction(sessionmaker_of(request)) as session:
        return {
            "data": service.serialize(
                await telegram_effects.preview_attachment(session, owner_of(auth), data)
            )
        }


@router.post("/api/telegram/forwards")
async def forward(
    data: dto.ForwardInput, request: Request, auth: AuthContext = Depends(authenticate)
):
    from swarmdeck.services import telegram_effects

    async with transaction(sessionmaker_of(request)) as session:
        return {
            "data": service.serialize(
                await telegram_effects.preview_forward(session, owner_of(auth), data)
            )
        }


@router.post("/api/telegram/queue/{id}/reconcile")
async def reconcile(
    id: uuid.UUID,
    data: dto.ReconcileInput,
    request: Request,
    auth: AuthContext = Depends(authenticate),
):
    from swarmdeck.services import telegram_effects

    async with transaction(sessionmaker_of(request)) as session:
        return {
            "data": service.serialize(
                await telegram_effects.reconcile(session, owner_of(auth), id, data)
            )
        }


@router.post("/api/telegram/schedules")
async def schedule(
    data: dto.ScheduleInput, request: Request, auth: AuthContext = Depends(authenticate)
):
    from swarmdeck.services.telegram_runtime import create_schedule

    async with transaction(sessionmaker_of(request)) as session:
        return {
            "data": service.serialize(await create_schedule(session, owner_of(auth), data))
        }


@router.post("/api/telegram/queue/{id}/cancel")
async def cancel(
    id: uuid.UUID,
    data: dto.RevisionInput,
    request: Request,
    auth: AuthContext = Depends(authenticate),
):
    async with transaction(sessionmaker_of(request)) as session:
        return {
            "data": service.serialize(
                await service.cancel_effect(session, owner_of(auth), id, data.expected_revision)
            )
        }


@router.post("/api/telegram/infrastructure/preview")
async def infrastructure(
    data: dto.InfrastructureInput, request: Request, auth: AuthContext = Depends(authenticate)
):
    async with transaction(sessionmaker_of(request)) as session:
        return {
            "data": service.serialize(
                await service.preview_infrastructure(session, owner_of(auth), data)
            )
        }


@router.post("/api/telegram/media")
async def media(data: dto.MediaInput, request: Request, auth: AuthContext = Depends(authenticate)):
    async with transaction(sessionmaker_of(request)) as session:
        return {
            "data": service.serialize(await service.add_media_job(session, owner_of(auth), data))
        }


@router.post("/api/telegram/media/{id}/run")
async def run_media(id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    worker = getattr(request.app.state, "telegram_media_worker", None)
    if worker is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    artifact = await worker.run_job(owner_of(auth), id)
    return {"data": artifact.model_dump(mode="json")}


@router.get("/api/telegram/sources/{id}/analytics")
async def analytics(id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    async with transaction(sessionmaker_of(request)) as session:
        return {"data": await service.analytics(session, owner_of(auth), id)}


@router.post("/api/telegram/sources/{id}/collect")
async def collect(id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    ingestion = getattr(request.app.state, "telegram_ingestion", None)
    if ingestion is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    return {"data": await ingestion.collect(owner, id)}


@router.post("/api/telegram/accounts/{id}/discover")
async def discover(
    id: uuid.UUID, data: DiscoverInput, request: Request, auth: AuthContext = Depends(authenticate)
):
    owner = owner_of(auth)
    ingestion = getattr(request.app.state, "telegram_ingestion", None)
    if ingestion is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    return {"data": await ingestion.discover(owner, id, data.query)}


async def agent_owner(session, auth):
    task = await session.get(Task, auth.task_id)
    if task is None:
        raise SwarmError(ErrorCode.not_found)
    return task.created_by


@agent_router.post("/agent/telegram/author")
async def author(
    data: AuthorInput, request: Request, auth: AuthContext = Depends(authenticate_agent)
):
    from swarmdeck.api.auth import bearer_token
    from swarmdeck.services.telegram_author import GatewayAuthor

    gateway = request.app.state.gateway
    if gateway is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    async with transaction(sessionmaker_of(request)) as session:
        owner = await agent_owner(session, auth)
    draft = dto.DraftInput.model_validate(data.model_dump(exclude={"model", "command_id"}))
    return {
        "data": await GatewayAuthor(sessionmaker_of(request), gateway).generate(
            owner,
            draft,
            auth=auth,
            run_token=bearer_token(request),
            model=data.model,
            command_id=data.command_id,
        )
    }


@agent_router.post("/agent/telegram/drafts/{id}/model-review")
async def model_review(
    id: uuid.UUID,
    data: ModelReviewInput,
    request: Request,
    auth: AuthContext = Depends(authenticate_agent),
):
    from swarmdeck.api.auth import bearer_token
    from swarmdeck.services.telegram_author import GatewayAuthor

    gateway = request.app.state.gateway
    if gateway is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    async with transaction(sessionmaker_of(request)) as session:
        owner = await agent_owner(session, auth)
    return {
        "data": await GatewayAuthor(sessionmaker_of(request), gateway).review(
            owner,
            id,
            data.expected_revision,
            auth=auth,
            run_token=bearer_token(request),
            model=data.model,
            command_id=data.command_id,
        )
    }


@agent_router.post("/agent/telegram/drafts")
async def agent_draft(
    data: dto.DraftInput, request: Request, auth: AuthContext = Depends(authenticate_agent)
):
    if data.task_id != auth.task_id:
        raise SwarmError(ErrorCode.forbidden)
    async with transaction(sessionmaker_of(request)) as session:
        owner = await agent_owner(session, auth)
        await service.authorize_task(
            session, owner, auth.task_id, data.bot_id, data.target_id, "draft", run_id=auth.run_id
        )
        return {"data": service.serialize(await service.create_draft(session, owner, data))}


@agent_router.post("/agent/telegram/chat/reply")
async def chat_reply(
    data: ChatReplyInput, request: Request, auth: AuthContext = Depends(authenticate_agent)
):
    from swarmdeck.api.auth import bearer_token
    from swarmdeck.services.telegram_author import GatewayAuthor

    gateway = request.app.state.gateway
    if gateway is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    async with transaction(sessionmaker_of(request)) as session:
        owner = await agent_owner(session, auth)
    message = dto.ChatInput.model_validate(data.model_dump(exclude={"model", "command_id"}))
    return {
        "data": await GatewayAuthor(sessionmaker_of(request), gateway).chat_reply(
            owner,
            message,
            auth=auth,
            run_token=bearer_token(request),
            model=data.model,
            command_id=data.command_id,
        )
    }


@agent_router.post("/agent/telegram/chat/context")
async def agent_chat(
    data: dto.ChatInput, request: Request, auth: AuthContext = Depends(authenticate_agent)
):
    if data.task_id != auth.task_id:
        raise SwarmError(ErrorCode.forbidden)
    async with transaction(sessionmaker_of(request)) as session:
        owner = await agent_owner(session, auth)
        return {"data": await service.chat_context(session, owner, data)}


@agent_router.post("/agent/telegram/media")
async def agent_media(
    data: dto.MediaInput, request: Request, auth: AuthContext = Depends(authenticate_agent)
):
    if data.task_id != auth.task_id:
        raise SwarmError(ErrorCode.forbidden)
    async with transaction(sessionmaker_of(request)) as session:
        owner = await agent_owner(session, auth)
        await service.authorize_task(
            session, owner, auth.task_id, data.bot_id, data.target_id, "media", run_id=auth.run_id
        )
        return {"data": service.serialize(await service.add_media_job(session, owner, data))}
