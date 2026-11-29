"""Реестр инструментов для владельца: список, добавление, правка по CAS (цена, включение, роли, ключ), проверка доступности,
выбор провайдера поиска. Платный вызов без известной цены отказывается (→ B29); хост инструмента — только из реестра (→ B38)."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import execute, read_envelope, require_revision
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.gateway import tool_adapters as ta
from swarmdeck.gateway.safe_fetch import SystemResolver
from swarmdeck.services import tool_registry as reg
from swarmdeck.services.commands import Outcome
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError
from swarmdeck.wire.types import rev_to_int

router = APIRouter()
_CREATE_FIELDS = {"name", "adapter", "base_url", "kind", "auth_scheme", "credential_id", "price_per_call_usd", "roles"}
_PATCH_FIELDS = {"name", "base_url", "credential_id", "price_per_call_usd", "enabled", "roles"}


class _Free(BaseModel):
    """Тело команды проверяет сервис, здесь — только объект."""

    model_config = ConfigDict(extra="allow")


def _invalid(field: str) -> SwarmError:
    return SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field=field, code="invalid")])


def _fields(data: dict[str, Any], allowed: set[str]) -> dict[str, Any]:
    extra = set(data) - allowed
    if extra:
        raise _invalid(sorted(extra)[0])
    values = dict(data)
    if "credential_id" in values and values["credential_id"] is not None:
        try:
            values["credential_id"] = uuid.UUID(str(values["credential_id"]))
        except ValueError:
            raise _invalid("credential_id") from None
    if "price_per_call_usd" in values:
        values["price_per_call_usd"] = reg.parse_price(values["price_per_call_usd"])
    for key in ("name", "base_url"):
        if key in values and not isinstance(values[key], str):
            raise _invalid(key)
    return values


def _outcome(tool: reg.ToolDef, **extra: Any) -> Outcome:
    return Outcome(entity_type="tool_def", entity_id=tool.tool_id, revision=tool.revision, result={**reg.tool_dict(tool), **extra})


async def _reach(tool: reg.ToolDef, resolver: Any, transport: httpx.AsyncBaseTransport | None) -> dict[str, Any]:
    """Доступность без трат: DNS+SSRF-проверка и один запрос БЕЗ ключа (ответ 401/404 тоже значит «достижим»)."""
    adapter = ta.ADAPTERS[tool.adapter]
    try:
        pinned = await ta.pin_tool(tool.base_url, adapter, resolver)
    except Exception:  # noqa: BLE001
        return {"reachable": False, "reason": "dns_or_policy"}
    from urllib.parse import urlsplit

    split = urlsplit(pinned.url)
    client = httpx.AsyncClient(transport=transport, timeout=10.0, follow_redirects=False, trust_env=False)
    try:
        response = await client.request(
            "GET", f"{split.scheme}://{split.netloc}/", headers={"Host": pinned.host_header, "User-Agent": "swarmdeck/1"},
            extensions=dict(pinned.extensions),
        )
    except (httpx.HTTPError, OSError):
        return {"reachable": False, "reason": "transport_error"}
    finally:
        await client.aclose()
    return {"reachable": True, "http_status": response.status_code}


@router.get("/api/tools")
async def list_tools(request: Request, auth: AuthContext = Depends(authenticate)):
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        tools = await reg.list_tools(session)
        provider, revision = await reg.get_search_provider(session)
    return {
        "schema_version": "0.2", "items": [reg.tool_dict(t) for t in tools], "roles": list(reg.ROLES), "kinds": list(reg.KINDS),
        "adapters": sorted(ta.ADAPTERS), "search": reg.settings_dict(provider, revision),
    }


@router.post("/api/tools")
async def create_tool(request: Request, auth: AuthContext = Depends(authenticate)):
    owner_id = owner_of(auth)
    envelope = await read_envelope(request)
    payload = _Free.model_validate(envelope.payload)

    async def handler(session) -> Outcome:
        values = _fields(envelope.payload, _CREATE_FIELDS)
        if "roles" in values and not isinstance(values["roles"], list):
            raise _invalid("roles")
        for required in ("name", "adapter", "base_url"):
            if required not in values:
                raise _invalid(required)
        if "roles" in values:
            values["roles"] = tuple(values["roles"])
        return _outcome(await reg.create_tool(session, actor_id=owner_id, **values))

    return await execute(
        request, auth=auth, command_kind="tool.create", target_scope="tool:new", target_id=None,
        envelope=envelope, payload=payload, handler=handler, ok_status=201,
    )


@router.patch("/api/tools/{tool_id}")
async def patch_tool(tool_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    owner_id = owner_of(auth)
    envelope = await read_envelope(request)
    expected = rev_to_int(require_revision(envelope))
    payload = _Free.model_validate(envelope.payload)

    async def handler(session) -> Outcome:
        values = _fields(envelope.payload, _PATCH_FIELDS)
        if "roles" in values and not isinstance(values["roles"], list):
            raise _invalid("roles")
        return _outcome(await reg.update_tool(session, tool_id, expected_revision=expected, actor_id=owner_id, **values))

    return await execute(
        request, auth=auth, command_kind="tool.patch", target_scope=f"tool:{tool_id}", target_id=tool_id,
        envelope=envelope, payload=payload, handler=handler,
    )


@router.post("/api/tools/{tool_id}/check")
async def check_tool(tool_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    owner_of(auth)
    envelope = await read_envelope(request)
    payload = _Free.model_validate(envelope.payload)

    async def handler(session) -> Outcome:
        tool = await reg.get_tool(session, tool_id)
        resolver = getattr(request.app.state, "tool_check_resolver", None) or SystemResolver()
        report = await _reach(tool, resolver, getattr(request.app.state, "tool_check_transport", None))
        return _outcome(tool, check={**report, "paid_call": False})

    return await execute(
        request, auth=auth, command_kind="tool.check", target_scope=f"tool:{tool_id}", target_id=tool_id,
        envelope=envelope, payload=payload, handler=handler,
    )


@router.get("/api/settings/search-provider")
async def get_search_provider(request: Request, auth: AuthContext = Depends(authenticate)):
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        provider, revision = await reg.get_search_provider(session)
    return reg.settings_dict(provider, revision)


@router.patch("/api/settings/search-provider")
async def patch_search_provider(request: Request, auth: AuthContext = Depends(authenticate)):
    owner_id = owner_of(auth)
    envelope = await read_envelope(request)
    expected = rev_to_int(require_revision(envelope))
    payload = _Free.model_validate(envelope.payload)

    async def handler(session) -> Outcome:
        if set(envelope.payload) != {"search_provider"}:
            raise _invalid("search_provider")
        provider, revision = await reg.set_search_provider(
            session, provider=envelope.payload["search_provider"], expected_revision=expected, actor_id=owner_id
        )
        return Outcome(entity_type="tool_settings", entity_id=reg.SETTINGS_ENTITY_ID, revision=revision, result=reg.settings_dict(provider, revision))

    return await execute(
        request, auth=auth, command_kind="tool.search_provider.set", target_scope="owner:settings:search-provider",
        target_id=reg.SETTINGS_ENTITY_ID, envelope=envelope, payload=payload, handler=handler,
    )
