"""Профили суточного обхода для владельца: чтение, создание, правка по CAS, ручной запуск обхода (C0-команды)."""

from __future__ import annotations

import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import execute, read_envelope, require_revision
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import profiles, tasks
from swarmdeck.services.commands import Outcome
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.profile import SearchProfile
from swarmdeck.wire.types import rev_to_int

router = APIRouter()


class _Env(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"] = "0.2"


class ProfileList(_Env):
    items: list[SearchProfile]


class ProfileEnvelope(_Env):
    data: SearchProfile


class _Free(BaseModel):
    """Тело команды проверяется сервисом профилей (строгая схема), здесь — только объект."""

    model_config = ConfigDict(extra="allow")


@router.get("/api/profiles", response_model=ProfileList)
async def list_profiles(request: Request, auth: AuthContext = Depends(authenticate)) -> ProfileList:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return ProfileList(items=await profiles.list_profiles(session))


@router.get("/api/profiles/{profile_id}", response_model=ProfileEnvelope)
async def get_profile(profile_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)) -> ProfileEnvelope:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return ProfileEnvelope(data=await profiles.get_profile(session, profile_id))


def _outcome(profile: SearchProfile, **extra: Any) -> Outcome:
    return Outcome(
        entity_type="profile", entity_id=uuid.UUID(profile.profile_id), revision=rev_to_int(profile.revision),
        result={**profile.model_dump(mode="json"), **extra},
    )


@router.post("/api/profiles")
async def create_profile(request: Request, auth: AuthContext = Depends(authenticate)):
    owner_of(auth)
    envelope = await read_envelope(request)
    payload = _Free.model_validate(envelope.payload)

    async def handler(session) -> Outcome:
        return _outcome(await profiles.create_profile(session, envelope.payload))

    return await execute(
        request, auth=auth, command_kind="profile.create", target_scope="profile:new", target_id=None,
        envelope=envelope, payload=payload, handler=handler, ok_status=201,
    )


@router.patch("/api/profiles/{profile_id}")
async def patch_profile(profile_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    owner_of(auth)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = _Free.model_validate(envelope.payload)

    async def handler(session) -> Outcome:
        return _outcome(await profiles.update_profile(session, profile_id, expected_revision=revision, patch=envelope.payload))

    return await execute(
        request, auth=auth, command_kind="profile.patch", target_scope=f"profile:{profile_id}", target_id=profile_id,
        envelope=envelope, payload=payload, handler=handler,
    )


@router.post("/api/profiles/{profile_id}/run")
async def run_profile_now(profile_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    """Ручной обход по профилю: та же задача искателя, что создаёт планировщик, но по просьбе владельца сейчас."""
    owner = owner_of(auth)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = _Free.model_validate(envelope.payload)

    async def handler(session) -> Outcome:
        profile = await profiles.get_profile(session, profile_id)
        if profile.revision != revision:
            raise SwarmError(ErrorCode.stale_revision, current_revision=profile.revision)
        task = await tasks.create_task(
            session, goal=profiles.sweep_goal(profile), created_by=owner, role="finder", params=profiles.pin(profile)
        )
        return Outcome(entity_type="task", entity_id=uuid.UUID(task.task_id), revision=rev_to_int(task.revision), result={"task": task.model_dump(mode="json")})

    return await execute(
        request, auth=auth, command_kind="profile.run", target_scope=f"profile:{profile_id}", target_id=profile_id,
        envelope=envelope, payload=payload, handler=handler, ok_status=201,
    )
