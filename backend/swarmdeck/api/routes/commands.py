from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.core.db import transaction
from swarmdeck.services.commands import lookup_owner_command
from swarmdeck.wire.envelope import CommandResult
from swarmdeck.wire.errors import ErrorCode, SwarmError

router = APIRouter()


@router.get("/api/commands/{command_id}", response_model=CommandResult)
async def get_command(
    command_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)
) -> CommandResult:
    """Квитанция команды владельца; чужая и отсутствующая неразличимы (оба not_found)."""
    if not auth.is_owner:
        raise SwarmError(ErrorCode.forbidden)
    async with transaction(sessionmaker_of(request)) as session:
        result = await lookup_owner_command(
            session, principal_id=auth.principal_id, command_id=command_id
        )
    if result is None:
        raise SwarmError(ErrorCode.not_found)
    return result
