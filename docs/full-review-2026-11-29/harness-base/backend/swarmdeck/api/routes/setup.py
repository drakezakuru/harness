"""Чек-лист первого запуска для владельца (только чтение)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import setup_status

router = APIRouter()


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    title: str
    done: bool
    hint: str
    where: str


class SetupResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"] = "0.2"
    items: list[Item]


@router.get("/api/setup", response_model=SetupResponse)
async def get_setup(request: Request, auth: AuthContext = Depends(authenticate)) -> SetupResponse:
    owner_of(auth)
    tools = getattr(request.app.state, "tools", None)
    async with transaction(sessionmaker_of(request)) as session:
        items = await setup_status.get_setup(session, search_configured=bool(tools is not None and tools.search_configured))
    return SetupResponse(items=[Item(**vars(i)) for i in items])
