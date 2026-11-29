"""Владелец: просмотр папок VPS и правка текстовых файлов (список, текст, скачивание, запись)."""

from __future__ import annotations

import asyncio
import logging
import uuid

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import text

from dontdo.guards.base import GuardViolation
from dontdo.guards.files import download_headers
from swarmdeck.api.app import authenticate
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import read_body
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import fsview
from swarmdeck.services import roy_control as roy_control_service
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard

router = APIRouter()
_NO_STORE = {"Cache-Control": "no-store"}
log = logging.getLogger("swarmdeck.fs")


class _Write(BaseModel):
    root: str
    path: str = Field(min_length=1, max_length=1024)
    text: str
    expected_sha256: str | None = Field(default=None, min_length=64, max_length=64)


def _roots(request: Request) -> list[fsview.FsRoot]:
    configured = getattr(request.app.state, "fs_roots", None)
    if configured is not None:
        return list(configured)
    try:
        return fsview.load_roots()
    except ValueError:
        raise SwarmError(ErrorCode.dependency_unavailable) from None


def _data(value) -> JSONResponse:
    return JSONResponse({"schema_version": "0.2", "data": value}, headers=_NO_STORE)


@router.get("/api/fs/roots")
async def fs_roots(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner_of(auth)
    return _data({"roots": [{"id": r.id, "label": r.label, "available": r.available} for r in _roots(request)]})


@router.get("/api/fs/list")
async def fs_list(request: Request, root: str = "", path: str = "", auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner_of(auth)
    try:
        selected = fsview.find_root(root, roots=_roots(request))
        return _data({"root": root, **fsview.list_dir(selected, path)})
    except GuardViolation as violation:
        raise error_from_guard(violation) from None


@router.get("/api/fs/read")
async def fs_read(request: Request, root: str = "", path: str = "", auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner_of(auth)
    try:
        selected = fsview.find_root(root, roots=_roots(request))
        return _data({"root": root, **fsview.read_preview(selected, path)})
    except GuardViolation as violation:
        raise error_from_guard(violation) from None


@router.get("/api/fs/download")
async def fs_download(request: Request, root: str = "", path: str = "", auth: AuthContext = Depends(authenticate)) -> StreamingResponse:
    owner_of(auth)
    try:
        selected = fsview.find_root(root, roots=_roots(request))
        blocks, name, size = await asyncio.to_thread(fsview.open_download, selected, path)
        headers = download_headers(name, "application/octet-stream")
    except GuardViolation as violation:
        raise error_from_guard(violation) from None
    headers["Content-Length"] = str(size)
    return StreamingResponse(blocks, headers=headers, media_type=headers["Content-Type"])


@router.post("/api/fs/write")
async def fs_write(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    """Атомарно заменить текст файла: backup до записи, защита от гонки, запись в roy_audit_log."""
    owner = owner_of(auth)
    raw = await read_body(request, limit=fsview.MAX_WRITE_BYTES * 2 + 4096)
    try:
        body = _Write.model_validate_json(raw)
    except ValidationError:
        raise SwarmError(ErrorCode.validation_error) from None
    try:
        selected = fsview.find_root(body.root, roots=_roots(request))
        result = await asyncio.to_thread(
            fsview.write_text,
            selected,
            body.path,
            body.text,
            expected_sha256=body.expected_sha256,
            backup_dir=fsview.backup_root(),
        )
    except GuardViolation as violation:
        raise error_from_guard(violation) from None

    audited = True
    try:
        entity_id = uuid.uuid5(uuid.NAMESPACE_URL, f"fs:{selected.id}:{result['path']}")
        async with transaction(request.app.state.sessionmaker) as session:
            revision = await session.scalar(
                text(
                    "SELECT COALESCE(max((payload->>'revision')::bigint), 0) + 1 "
                    "FROM roy_audit_log "
                    "WHERE payload->>'entity_type' = 'fs_file' "
                    "AND payload->>'entity_id' = :entity"
                ),
                {"entity": str(entity_id)},
            )
            await roy_control_service._audit(
                session,
                actor_id=owner,
                action="fs.write",
                entity_type="fs_file",
                entity_id=entity_id,
                before={"sha256": result["before_sha256"], "bytes": result["before_bytes"]},
                after={"sha256": result["sha256"], "bytes": result["bytes"]},
                revision=int(revision or 1),
            )
    except Exception:  # noqa: BLE001 — файл уже записан; сбой аудита не должен скрывать результат
        log.exception("fs.write: аудит не записан")
        audited = False

    return _data({**result, "root": selected.id, "audit": audited})
