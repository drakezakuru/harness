from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.core.db import transaction
from swarmdeck.services import operations
from swarmdeck.wire import c04_operation as dto
from swarmdeck.wire.errors import ErrorCode, SwarmError

router = APIRouter()


class OperationEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"] = "0.2"
    data: dto.ExternalOperation


@router.get("/api/operations/{operation_id}", response_model=OperationEnvelope)
async def get_operation(
    operation_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)
) -> OperationEnvelope:
    """Исход внешнего действия по operation_id (не по command_id); чтение ничего не отправляет."""
    if not auth.is_owner:
        raise SwarmError(ErrorCode.forbidden)
    async with transaction(sessionmaker_of(request)) as session:
        view = await operations.get_operation(session, operation_id)
    if view is None:
        raise SwarmError(ErrorCode.not_found)
    return OperationEnvelope(data=view)
