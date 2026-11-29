"""Владелец: metadata/download артефактов и conditional save защищённых файлов."""

from __future__ import annotations

import base64
import mimetypes
import uuid
from collections.abc import Iterator, Mapping
from datetime import datetime
from io import BytesIO
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import TypeAdapter, ValidationError

from dontdo.guards.base import GuardViolation
from dontdo.guards.files import download_headers
from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import read_body
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.services import artifacts, files
from swarmdeck.services.artifacts import ArtifactStorage
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard, error_from_validation
from swarmdeck.wire.types import Digest, Revision

router = APIRouter()
FILE_ENDPOINT_BODY_BYTES = 3 * 1024 * 1024
_REVISION = TypeAdapter(Revision)
_DIGEST = TypeAdapter(Digest)


def _storage(request: Request) -> ArtifactStorage:
    storage = getattr(request.app.state, "artifact_storage", None)
    if not isinstance(storage, ArtifactStorage):
        raise SwarmError(ErrorCode.dependency_unavailable)
    return storage


def _roots(request: Request) -> Mapping[uuid.UUID | str, str | Path]:
    roots = getattr(request.app.state, "protected_roots", None)
    if not isinstance(roots, Mapping):
        raise SwarmError(ErrorCode.dependency_unavailable)
    return roots


def _stream(source) -> Iterator[bytes]:
    try:
        while block := source.read(64 * 1024):
            yield block
    finally:
        source.close()


def _data_response(value) -> JSONResponse:
    return JSONResponse(
        {"schema_version": "0.2", "data": value.model_dump(mode="json")},
        headers={"Cache-Control": "no-store"},
    )


def _download_headers(filename: str, media_type: str) -> dict[str, str]:
    try:
        return download_headers(filename, media_type)
    except GuardViolation as violation:
        raise error_from_guard(violation) from None


def _header_value(adapter: TypeAdapter, value: str | None) -> str:
    if value is None:
        raise SwarmError(ErrorCode.validation_error)
    try:
        return adapter.validate_python(value)
    except ValidationError as exc:
        raise error_from_validation(exc) from exc


def _encode_cursor(key: tuple[datetime, uuid.UUID]) -> str:
    return base64.urlsafe_b64encode(f"{key[0].isoformat()}|{key[1]}".encode()).decode().rstrip("=")


def _decode_cursor(value: str) -> tuple[datetime, uuid.UUID]:
    try:
        stamp, artifact_id = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)).decode().split("|")
        parsed = datetime.fromisoformat(stamp)
        if parsed.tzinfo is None:
            raise ValueError
        return parsed, uuid.UUID(artifact_id)
    except (ValueError, UnicodeDecodeError):
        raise SwarmError(ErrorCode.validation_error) from None


@router.get("/api/artifacts")
async def list_artifacts(
    request: Request, before: str | None = None, limit: int = 50, auth: AuthContext = Depends(authenticate)
) -> JSONResponse:
    """Все файлы владельца страницами по 50 (до 100), новые сверху; `before` — непрозрачный курсор из `next_cursor`."""
    owner = owner_of(auth)
    if not 1 <= limit <= 100:
        raise SwarmError(ErrorCode.validation_error)
    key = None if before is None else _decode_cursor(before)
    async with sessionmaker_of(request)() as session:
        items, more = await artifacts.list_owner_artifacts(session, owner_id=owner, before=key, limit=limit)
    return JSONResponse(
        {
            "schema_version": "0.2", "items": [{**item.model_dump(mode="json"), "task_id": item.task_id} for item in items],
            "next_cursor": None if more is None else _encode_cursor(more),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/tasks/{task_id}/artifacts")
async def list_task_artifacts(
    request: Request, task_id: uuid.UUID, auth: AuthContext = Depends(authenticate)
) -> JSONResponse:
    owner = owner_of(auth)
    async with sessionmaker_of(request)() as session:
        items = await artifacts.list_task_artifacts(session, owner_id=owner, task_id=task_id)
    return JSONResponse(
        {"schema_version": "0.2", "items": [item.model_dump(mode="json") for item in items]},
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/artifacts/{artifact_id}")
async def get_artifact(
    request: Request, artifact_id: str, auth: AuthContext = Depends(authenticate)
) -> JSONResponse:
    owner = owner_of(auth)
    async with sessionmaker_of(request)() as session:
        metadata = await artifacts.get_artifact_meta(
            session, owner_id=owner, artifact_id=artifact_id
        )
    return _data_response(metadata)


@router.get("/api/artifacts/{artifact_id}/content")
async def get_artifact_content(
    request: Request, artifact_id: str, auth: AuthContext = Depends(authenticate)
) -> StreamingResponse:
    owner = owner_of(auth)
    async with sessionmaker_of(request)() as session:
        metadata = await artifacts.get_artifact_meta(
            session, owner_id=owner, artifact_id=artifact_id
        )
    source = artifacts.open_artifact(_storage(request), metadata)
    headers = _download_headers(f"artifact-{metadata.artifact_id}", metadata.mime_type)
    return StreamingResponse(_stream(source), headers=headers)


@router.get("/api/files/{file_id}")
async def get_file(
    request: Request, file_id: str, auth: AuthContext = Depends(authenticate)
) -> JSONResponse:
    owner = owner_of(auth)
    async with sessionmaker_of(request)() as session:
        metadata = await files.get_file_meta(
            session, _roots(request), owner_id=owner, file_id=file_id
        )
    return _data_response(metadata)


@router.get("/api/files/{file_id}/content")
async def get_file_content(
    request: Request, file_id: str, auth: AuthContext = Depends(authenticate)
) -> StreamingResponse:
    owner = owner_of(auth)
    roots = _roots(request)
    async with sessionmaker_of(request)() as session:
        metadata = await files.get_file_meta(session, roots, owner_id=owner, file_id=file_id)
    body = files.read_file_content(roots, metadata).encode("utf-8")
    mime_type, _encoding = mimetypes.guess_type(metadata.relative_name)
    headers = _download_headers(metadata.relative_name, mime_type or "application/octet-stream")
    return StreamingResponse(_stream(BytesIO(body)), headers=headers)


@router.put("/api/files/{file_id}")
async def put_file(
    request: Request, file_id: str, auth: AuthContext = Depends(authenticate)
) -> JSONResponse:
    owner = owner_of(auth)
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "text/plain":
        raise SwarmError(ErrorCode.validation_error)
    body = await read_body(request, limit=FILE_ENDPOINT_BODY_BYTES)
    try:
        content = body.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise SwarmError(ErrorCode.validation_error) from exc

    revision = _header_value(_REVISION, request.headers.get("x-expected-revision"))
    etag = request.headers.get("if-match")
    if etag is not None and len(etag) >= 2 and etag[0] == etag[-1] == '"':
        etag = etag[1:-1]
    digest = _header_value(_DIGEST, etag)
    roots = _roots(request)
    maker = sessionmaker_of(request)
    async with maker() as session:
        metadata = await files.get_file_meta(session, roots, owner_id=owner, file_id=file_id)

    async with maker() as session:
        pending = await files.write_file(
            session,
            _storage(request),
            roots,
            metadata,
            owner_id=owner,
            expected_revision=revision,
            expected_digest=digest,
            text=content,
            correlation_id=getattr(request.state, "correlation_id", None),
        )
        await session.commit()

    files.publish_file_write(roots, pending)
    async with maker() as session:
        saved = await files.finalize_file_write(
            session,
            pending,
            correlation_id=getattr(request.state, "correlation_id", None),
        )
        await session.commit()
    return _data_response(saved)
