"""`GET /api/agents`: двухуровневый список воркеров и задач с upstream и health."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import agent_list, model_registry

router = APIRouter()


@router.get("/api/agents")
async def list_agents(
    request: Request, group: str = "swarm", project: uuid.UUID | None = None, auth: AuthContext = Depends(authenticate),
) -> dict[str, Any]:
    owner = owner_of(auth)
    registry = model_registry.load_registry()
    default_ref = model_registry.default_ref(registry) if registry is not None else None
    async with transaction(sessionmaker_of(request)) as session:
        return await agent_list.list_agents(
            session, group=group, project_id=project, default_ref=default_ref, registry_available=registry is not None, viewer=owner,
        )
