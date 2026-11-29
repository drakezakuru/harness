"""Владелец: экран «Копии роя» — список рабочих папок и удаление выбранной (T-19).

Система сама ничего не чистит (решение владельца 3): маршрут — только инструмент. Удаление требует подтверждения
(`confirm` равен имени папки), отказывает для активных и служебных копий и пишет запись в общий журнал аудита.
"""

from __future__ import annotations

import asyncio
import logging
import uuid

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from swarmdeck.api.app import authenticate
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import read_body
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import roy_control as roy_control_service
from swarmdeck.services import roy_copies
from swarmdeck.wire.errors import ErrorCode, SwarmError

router = APIRouter()
_NO_STORE = {"Cache-Control": "no-store"}
log = logging.getLogger("swarmdeck.roy_copies")

_CODES = {
    "invalid_name": ErrorCode.validation_error,
    "confirm_mismatch": ErrorCode.validation_error,
    "not_found": ErrorCode.not_found,
    "protected": ErrorCode.forbidden,
    "active": ErrorCode.state_conflict,
    "unmount_failed": ErrorCode.state_conflict,
}


class _Delete(BaseModel):
    confirm: str


def _data(value) -> JSONResponse:
    return JSONResponse({"schema_version": "0.2", "data": value}, headers=_NO_STORE)


def _root(request: Request):
    return getattr(request.app.state, "copies_root", None)


def _proc(request: Request):
    return getattr(request.app.state, "copies_proc", None)


@router.get("/api/roy/copies")
async def list_copies(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner_of(auth)
    kwargs = {} if _proc(request) is None else {"proc": _proc(request)}
    items = await asyncio.to_thread(roy_copies.list_copies, _root(request), **kwargs)
    return _data({
        "items": [
            {"name": c.name, "size_bytes": c.size_bytes, "modified_at": c.modified_at, "active": c.active,
             "protected": c.protected, "active_reason": c.active_reason}
            for c in items
        ],
        "total_bytes": sum(c.size_bytes for c in items),
    })


@router.delete("/api/roy/copies/{name}")
async def delete_copy(request: Request, name: str, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner = owner_of(auth)
    try:
        body = _Delete.model_validate_json(await read_body(request, limit=4096))
    except ValidationError:
        raise SwarmError(ErrorCode.validation_error) from None
    kwargs = {} if _proc(request) is None else {"proc": _proc(request)}
    try:
        freed = await asyncio.to_thread(roy_copies.delete_copy, name, body.confirm, _root(request), **kwargs)
    except roy_copies.CopyError as exc:
        raise SwarmError(_CODES[exc.code]) from None
    audited = True
    try:
        async with transaction(request.app.state.sessionmaker) as session:
            await roy_control_service._audit(
                session, actor_id=owner, action="roy.copy.delete", entity_type="roy_copy",
                entity_id=uuid.uuid5(uuid.NAMESPACE_URL, f"roy-copy:{name}"),
                before={"name": name, "size_bytes": freed}, after={"deleted": True}, revision=1,
            )
    except Exception:  # noqa: BLE001 — папка уже удалена; сбой аудита не скрывает результат
        log.exception("roy.copy.delete: аудит не записан")
        audited = False
    return _data({"name": name, "freed_bytes": freed, "audit": audited})
