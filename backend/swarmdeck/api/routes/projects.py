"""Проекты-папки и их сессии (owner API)."""

from __future__ import annotations

import asyncio
import uuid

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, StrictBool
from sqlalchemy import text

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import project_snapshots, projects, roles, session_guard
from swarmdeck.services.roles import Action
from swarmdeck.wire.errors import ErrorCode, SwarmError


def _owner_only(auth: AuthContext = Depends(authenticate)) -> None:
    owner_of(auth)


router = APIRouter(dependencies=[Depends(_owner_only)])


async def _require_project(session, project_id: uuid.UUID, owner: uuid.UUID, action: Action) -> dict:
    project = await projects.get_project(session, project_id)
    roles.require(roles.author_role(owner, uuid.UUID(project["author_id"])), action)
    return project


class ProjectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str


class ProjectPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    archived: StrictBool | None = None


class SessionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = ""


class SessionPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None = None
    archived: StrictBool | None = None
    mode: str | None = None


@router.get("/api/projects")
async def list_projects(request: Request, archived: bool = False, auth: AuthContext = Depends(authenticate)):
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return {"items": await projects.list_projects(session, include_archived=archived)}


@router.post("/api/projects", status_code=201)
async def create_project(body: ProjectCreate, request: Request, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return await projects.create_project(session, name=body.name, author_id=owner)


@router.patch("/api/projects/{project_id}")
async def patch_project(project_id: uuid.UUID, body: ProjectPatch, request: Request, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        await _require_project(session, project_id, owner, Action.manage)
        return await projects.update_project(session, project_id, name=body.name, archived=body.archived)


@router.delete("/api/projects/{project_id}", status_code=204)
async def delete_project(project_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        await _require_project(session, project_id, owner, Action.manage)
        await projects.delete_project(session, project_id)


class SettingsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mask_enabled: StrictBool
    mask_patterns: list[str] = []
    workdir: str | None = None
    default_model: str | None = None


@router.get("/api/projects/{project_id}/settings")
async def get_project_settings(project_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        await _require_project(session, project_id, owner, Action.view_live)
        return await projects.get_settings(session, project_id)


@router.put("/api/projects/{project_id}/settings")
async def put_project_settings(project_id: uuid.UUID, body: SettingsBody, request: Request, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        await _require_project(session, project_id, owner, Action.manage)
        return await projects.put_settings(
            session, project_id, mask_enabled=body.mask_enabled, mask_patterns=body.mask_patterns,
            workdir=body.workdir, default_model=body.default_model, actor_id=owner,
        )


@router.get("/api/projects/{project_id}/sessions")
async def project_sessions(project_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        await projects.get_project(session, project_id)
        return {"items": projects.status_only(await projects.list_sessions(session, project_id), owner)}


@router.get("/api/sessions/unassigned")
async def unassigned_sessions(request: Request, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return {"items": projects.status_only(await projects.list_sessions(session, None), owner)}


@router.post("/api/projects/{project_id}/sessions", status_code=201)
async def create_project_session(project_id: uuid.UUID, body: SessionCreate, request: Request, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        await _require_project(session, project_id, owner, Action.write)
        return await projects.create_session(session, project_id, title=body.title, author_id=owner)


class PermissionDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: str


@router.patch("/api/sessions/{session_id}", status_code=204)
async def patch_session(session_id: uuid.UUID, body: SessionPatch, request: Request, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        await projects.require_session_author(session, session_id, owner)
        ctx = await projects.session_context(session, session_id)
        if body.mode == "full_access" and ctx["mode"] != "full_access" and ctx["workdir"]:
            # Снапшот до переключения: если копия не удалась, полный доступ не включаем.
            await asyncio.to_thread(
                project_snapshots.snapshot_before_full_access,
                ctx["workdir"],
                project_id=uuid.UUID(ctx["project_id"]) if ctx["project_id"] else None,
            )
        await projects.update_session(session, session_id, title=body.title, archived=body.archived, mode=body.mode)


@router.get("/api/sessions/{session_id}/permissions")
async def session_permissions(session_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        await projects.require_session_author(session, session_id, owner, Action.view_live)
        return {"items": await session_guard.pending(session, session_id)}


@router.post("/api/sessions/{session_id}/permissions/{request_id}")
async def decide_session_permission(
    session_id: uuid.UUID, request_id: uuid.UUID, body: PermissionDecision,
    request: Request, auth: AuthContext = Depends(authenticate),
):
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        await projects.require_session_author(session, session_id, owner)
        found = (await session.execute(
            text("SELECT 1 FROM session_permission_requests WHERE id = :i AND session_id = :s"),
            {"i": request_id, "s": session_id},
        )).one_or_none()
        if found is None:
            raise SwarmError(ErrorCode.not_found)
        return await session_guard.decide(session, request_id, decision=body.decision, actor_id=owner)
