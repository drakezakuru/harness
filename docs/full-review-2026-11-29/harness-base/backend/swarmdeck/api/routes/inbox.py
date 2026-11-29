"""Additive read-only inbox. Registered by the existing router discovery."""

from fastapi import APIRouter, Depends, Request

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services.inbox import list_inbox
from swarmdeck.wire.inbox import InboxKind, InboxPage

router = APIRouter()


@router.get("/api/inbox", response_model=InboxPage)
async def inbox(
    request: Request, kind: InboxKind | None = None, cursor: str | None = None,
    limit: int = 50, auth: AuthContext = Depends(authenticate),
) -> InboxPage:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return await list_inbox(session, owner_id=owner, kind=kind, cursor=cursor, limit=limit)
