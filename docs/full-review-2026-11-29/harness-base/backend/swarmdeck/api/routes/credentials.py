"""Закрытый transport для приёма и управления ключами владельца."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, SecretStr, StrictBool, StrictStr, ValidationError
from sqlalchemy import any_, select

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.core.crypto import CryptoKeyRing, SecretValue
from swarmdeck.core.db import transaction
from swarmdeck.core.models.credentials import SourceRow
from swarmdeck.core.models.source_models import SourceModelRow
from swarmdeck.services import source_models
from swarmdeck.services.credentials import (
    delete_credential_secret,
    ingest_credential,
    list_credentials,
    set_manual_enabled,
)
from swarmdeck.services.sources import create_source, list_sources, set_source_manual_enabled
from swarmdeck.wire.c18_credentials import CredentialKind
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_validation
from swarmdeck.wire.types import ID, Revision, Time, parse_time

router = APIRouter()
_BODY_LIMIT = 32 * 1024
class CredentialIngestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"]
    command_id: ID
    expected_revision: Literal[None]
    provider: StrictStr
    kind: CredentialKind
    zone: Literal["owner"]
    endpoint_policy_id: ID
    secret: SecretStr
    label: StrictStr | None = None
    expires_at: Time | None = None


class ManualEnabledBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"]
    expected_revision: Revision
    manual_enabled: StrictBool


class DeleteSecretBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"]
    expected_revision: Revision


class SourceCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"]
    credential_id: ID
    kind: Literal["provider", "bridge"] = "provider"
    base_url: StrictStr
    endpoint_policy_id: ID
    protocol: Literal["openai_chat", "anthropic_messages"] = "openai_chat"
    model_aliases: list[StrictStr] = []
    capabilities: list[StrictStr] = []
    input_price_usd_per_million: StrictStr | None = None
    output_price_usd_per_million: StrictStr | None = None


class SourceModelBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"]
    expected_revision: Revision
    upstream_model: StrictStr
    max_output_cap: int
    default_max_output: int
    paid: StrictBool = True
    free_confirmed: StrictBool = False


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Повтор поля.")
        value[key] = item
    return value


async def _read_json(request: Request) -> tuple[dict[str, object], bytes]:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > _BODY_LIMIT:
                raise SwarmError(ErrorCode.payload_too_large)
        except ValueError:
            raise SwarmError(ErrorCode.validation_error) from None
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > _BODY_LIMIT:
            raise SwarmError(ErrorCode.payload_too_large)
        chunks.append(chunk)
    body = b"".join(chunks)
    try:
        parsed = json.loads(body, object_pairs_hook=_no_duplicate_keys)
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
        raise SwarmError(ErrorCode.validation_error) from None
    if not isinstance(parsed, dict):
        raise SwarmError(ErrorCode.validation_error)
    return parsed, body


def _validated[ModelType: BaseModel](model: type[ModelType], data: dict[str, object]) -> ModelType:
    try:
        return model.model_validate(data)
    except ValidationError as error:
        if "secret" in data:
            data["secret"] = ""
        raise error_from_validation(error) from None


def _owner(auth: AuthContext) -> UUID:
    if not auth.is_owner or auth.owner_id is None:
        raise SwarmError(ErrorCode.forbidden)
    return auth.owner_id


def _keys(request: Request) -> tuple[CryptoKeyRing, bytes]:
    master_keys = getattr(request.app.state, "credential_keys", None)
    hmac_key = getattr(request.app.state, "credential_hmac_key", None)
    if not isinstance(master_keys, CryptoKeyRing) or not isinstance(hmac_key, bytes):
        raise SwarmError(ErrorCode.dependency_unavailable)
    return master_keys, hmac_key


def _response(data: BaseModel, status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        {"schema_version": "0.2", "data": data.model_dump(mode="json")},
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/credentials")
async def get_credentials(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    """Список ключей для владельца: маски, состояние и связанные источники; секретов нет."""
    _owner(auth)
    async with transaction(sessionmaker_of(request)) as session:
        items = await list_credentials(session)
    return JSONResponse(
        {"schema_version": "0.2", "data": {"items": [item.model_dump(mode="json") for item in items]}},
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/sources")
async def get_sources(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    _owner(auth)
    async with transaction(sessionmaker_of(request)) as session:
        items = await list_sources(session)
        enabled_models = (await session.execute(
            select(SourceModelRow.source_id, SourceModelRow.alias)
            .join(SourceRow, SourceRow.source_id == SourceModelRow.source_id)
            .where(
                SourceRow.manual_enabled.is_(True),
                SourceRow.protocol == "openai_chat",
                SourceModelRow.enabled.is_(True),
                SourceModelRow.alias == any_(SourceRow.model_aliases),
            )
        )).all()
    aliases_by_source: dict[UUID, list[str]] = {}
    for source_id, alias in enabled_models:
        aliases_by_source.setdefault(source_id, []).append(alias)
    source_items = []
    for item in items:
        value = item.model_dump(mode="json")
        value["enabled_model_aliases"] = sorted(aliases_by_source.get(UUID(item.source_id), []))
        source_items.append(value)
    return JSONResponse(
        {"schema_version": "0.2", "data": {"items": source_items}},
        headers={"Cache-Control": "no-store"},
    )


@router.post("/api/sources")
async def create_source_route(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner_id = _owner(auth)
    parsed, _ = await _read_json(request)
    body = _validated(SourceCreateBody, parsed)
    async with transaction(sessionmaker_of(request)) as session:
        result = await create_source(
            session, credential_id=body.credential_id, kind=body.kind, base_url=body.base_url, endpoint_policy_id=body.endpoint_policy_id,
            protocol=body.protocol, model_aliases=body.model_aliases, capabilities=body.capabilities, actor_id=str(owner_id),
            owner_authorized=True, input_price_usd_per_million=body.input_price_usd_per_million,
            output_price_usd_per_million=body.output_price_usd_per_million,
        )
    return _response(result, status_code=201)


@router.patch("/api/sources/{source_id}")
async def patch_source(source_id: ID, request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner_id = _owner(auth)
    parsed, _ = await _read_json(request)
    body = _validated(ManualEnabledBody, parsed)
    async with transaction(sessionmaker_of(request)) as session:
        result = await set_source_manual_enabled(
            session, source_id, body.manual_enabled, expected_revision=body.expected_revision, actor_id=str(owner_id), owner_authorized=True
        )
    return _response(result)


@router.put("/api/sources/{source_id}/models/{alias}")
async def put_source_model(source_id: ID, alias: str, request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner_id = _owner(auth)
    parsed, _ = await _read_json(request)
    body = _validated(SourceModelBody, parsed)
    async with transaction(sessionmaker_of(request)) as session:
        result = await source_models.set_source_model(
            session, source_id, expected_revision=body.expected_revision, alias=alias, upstream_model=body.upstream_model,
            max_output_cap=body.max_output_cap, default_max_output=body.default_max_output, actor_id=str(owner_id),
            owner_authorized=True, paid=body.paid, free_confirmed=body.free_confirmed,
        )
    return _response(result)


@router.post("/api/sources/{source_id}/check")
async def check_source(source_id: ID, request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    """Техническая проверка (живость `GET {base_url}/models`) по просьбе владельца; не сверка модели и не автоматика."""
    owner_id = _owner(auth)
    gateway = request.app.state.gateway
    if gateway is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    result = await gateway.check_liveness(UUID(source_id), actor_id=str(owner_id))
    return JSONResponse({"schema_version": "0.2", "data": result}, headers={"Cache-Control": "no-store"})


@router.post("/api/credentials")
async def create_credential(
    request: Request, auth: AuthContext = Depends(authenticate)
) -> JSONResponse:
    owner_id = _owner(auth)
    parsed, raw_body = await _read_json(request)
    secret_value: SecretValue | None = None
    try:
        body = _validated(CredentialIngestBody, parsed)
        secret_value = SecretValue(body.secret.get_secret_value())
        body.secret = SecretStr("")
        if "secret" in parsed:
            parsed["secret"] = ""
        del raw_body
        master_keys, hmac_key = _keys(request)
        expires_at: datetime | None = parse_time(body.expires_at) if body.expires_at else None
        async with transaction(sessionmaker_of(request)) as session:
            result = await ingest_credential(
                session,
                provider=body.provider,
                kind=body.kind,
                label=body.label or body.provider,
                secret=secret_value,
                master_keys=master_keys,
                hmac_key=hmac_key,
                hmac_version=getattr(request.app.state, "credential_hmac_version", 1),
                actor_id=str(owner_id),
                zone="owner",
                expires_at=expires_at,
                command_id=body.command_id,
                endpoint_policy_id=body.endpoint_policy_id,
                owner_authorized=True,
            )
        return _response(result, status_code=201)
    finally:
        if secret_value is not None:
            secret_value.clear()
        if "secret" in parsed:
            parsed["secret"] = ""


@router.patch("/api/credentials/{credential_id}")
async def patch_credential(
    credential_id: ID,
    request: Request,
    auth: AuthContext = Depends(authenticate),
) -> JSONResponse:
    owner_id = _owner(auth)
    parsed, _ = await _read_json(request)
    body = _validated(ManualEnabledBody, parsed)
    async with transaction(sessionmaker_of(request)) as session:
        result = await set_manual_enabled(
            session,
            credential_id,
            body.manual_enabled,
            expected_revision=body.expected_revision,
            actor_id=str(owner_id),
            owner_authorized=True,
        )
    return _response(result)


@router.delete("/api/credentials/{credential_id}/secret")
async def delete_secret(
    credential_id: ID,
    request: Request,
    auth: AuthContext = Depends(authenticate),
) -> JSONResponse:
    owner_id = _owner(auth)
    parsed, _ = await _read_json(request)
    body = _validated(DeleteSecretBody, parsed)
    async with transaction(sessionmaker_of(request)) as session:
        result = await delete_credential_secret(
            session,
            credential_id,
            expected_revision=body.expected_revision,
            actor_id=str(owner_id),
            owner_authorized=True,
        )
    return _response(result)
