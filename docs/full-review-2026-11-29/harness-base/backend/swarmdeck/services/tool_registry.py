"""Реестр инструментов агентов: поиск, веб-агент, соцсети. Всё меняет только владелец (CAS по ревизии, аудит).

Хост инструмента выводится из `base_url` (https:443, → B38) и не вводится отдельно; платный вызов без известной цены отказывается
(→ B29): цену задаёт владелец. Включение инструмента включает и его ключ — в той же транзакции и с записью в аудит ключей.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards import network as net
from dontdo.guards.base import GuardViolation
from swarmdeck.gateway.tool_adapters import ADAPTERS
from swarmdeck.roy_control import audit as roy_audit
from swarmdeck.services import credentials
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError, error_from_guard
from swarmdeck.wire.types import _check_money, format_time, int_to_rev

KINDS = ("search", "web_agent", "social_api", "other")
AUTH_SCHEMES = ("bearer", "x_api_key")
ROLES = ("researcher", "finder", "recruiter", "browser", "coder", "reviewer", "designer")
DEFAULT_ROLES = ("researcher", "finder")
SEARCH_PROVIDERS = ("searxng", "parallel")
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{1,39}")
SETTINGS_ENTITY_ID = uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/tool-settings")
UNSET: Any = object()

_COLUMNS = (
    "t.tool_id, t.name, t.kind, t.adapter, t.base_url, t.host, t.auth_scheme, t.credential_id, t.price_per_call_usd, "
    "t.enabled, t.revision, t.created_at, t.updated_at, c.label AS credential_label, c.provider AS credential_provider, "
    "c.mask AS credential_mask, c.manual_enabled AS credential_enabled, c.health AS credential_health"
)


@dataclass(frozen=True)
class ToolDef:
    tool_id: uuid.UUID
    name: str
    kind: str
    adapter: str
    base_url: str
    host: str
    auth_scheme: str
    credential_id: uuid.UUID | None
    price_per_call_usd: Decimal | None
    enabled: bool
    revision: int
    roles: tuple[str, ...]
    created_at: str
    updated_at: str
    credential: dict[str, Any] | None


def _invalid(field: str, code: str = "invalid") -> SwarmError:
    return SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field=field, code=code)])


def money_str(value: Decimal | None) -> str | None:
    return None if value is None else format(value.normalize(), "f")


def parse_price(value: object) -> Decimal | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _invalid("price_per_call_usd")
    try:
        _check_money(value)
    except ValueError:
        raise _invalid("price_per_call_usd") from None
    return Decimal(value)


def tool_dict(tool: ToolDef) -> dict[str, Any]:
    return {
        "tool_id": str(tool.tool_id), "name": tool.name, "kind": tool.kind, "adapter": tool.adapter, "base_url": tool.base_url,
        "host": tool.host, "auth_scheme": tool.auth_scheme, "credential_id": None if tool.credential_id is None else str(tool.credential_id),
        "credential": tool.credential, "price_per_call_usd": money_str(tool.price_per_call_usd), "enabled": tool.enabled,
        "revision": int_to_rev(tool.revision), "roles": list(tool.roles), "created_at": tool.created_at, "updated_at": tool.updated_at,
    }


def _from_row(row: Any, roles: tuple[str, ...]) -> ToolDef:
    credential = None
    if row.credential_id is not None:
        credential = {
            "label": row.credential_label, "provider": row.credential_provider, "mask": row.credential_mask,
            "manual_enabled": row.credential_enabled, "health": row.credential_health,
        }
    return ToolDef(
        row.tool_id, row.name, row.kind, row.adapter, row.base_url, row.host, row.auth_scheme, row.credential_id,
        row.price_per_call_usd, row.enabled, row.revision, roles, format_time(row.created_at), format_time(row.updated_at), credential,
    )


async def _roles(session: AsyncSession, ids: list[uuid.UUID]) -> dict[uuid.UUID, tuple[str, ...]]:
    if not ids:
        return {}
    rows = (await session.execute(
        text("SELECT tool_id, role FROM tool_role_allow WHERE tool_id = ANY(:ids) ORDER BY role"), {"ids": ids}
    )).all()
    found: dict[uuid.UUID, list[str]] = {}
    for row in rows:
        found.setdefault(row.tool_id, []).append(row.role)
    return {k: tuple(v) for k, v in found.items()}


async def list_tools(session: AsyncSession) -> list[ToolDef]:
    rows = (await session.execute(text(
        f"SELECT {_COLUMNS} FROM tool_defs t LEFT JOIN credentials c ON c.credential_id = t.credential_id ORDER BY t.name"
    ))).all()
    roles = await _roles(session, [r.tool_id for r in rows])
    return [_from_row(r, roles.get(r.tool_id, ())) for r in rows]


async def get_tool(session: AsyncSession, tool_id: uuid.UUID, *, lock: bool = False) -> ToolDef:
    if lock:  # блокируем только строку инструмента: FOR UPDATE нельзя с внешним соединением
        locked = (await session.execute(text("SELECT tool_id FROM tool_defs WHERE tool_id = :i FOR UPDATE"), {"i": tool_id})).one_or_none()
        if locked is None:
            raise SwarmError(ErrorCode.not_found)
    row = (await session.execute(text(
        f"SELECT {_COLUMNS} FROM tool_defs t LEFT JOIN credentials c ON c.credential_id = t.credential_id WHERE t.tool_id = :i"
    ), {"i": tool_id})).one_or_none()
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return _from_row(row, (await _roles(session, [tool_id])).get(tool_id, ()))


async def get_tool_by_name(session: AsyncSession, name: str) -> ToolDef | None:
    found = await session.scalar(text("SELECT tool_id FROM tool_defs WHERE name = :n"), {"n": name})
    return None if found is None else await get_tool(session, found)


def derive_host(base_url: str) -> str:
    try:
        return net.registry_host(base_url)
    except GuardViolation as violation:
        raise error_from_guard(violation) from None


def _check_roles(roles: object) -> tuple[str, ...]:
    if not isinstance(roles, (list, tuple)) or not all(isinstance(r, str) and r in ROLES for r in roles):
        raise _invalid("roles")
    return tuple(sorted(set(roles)))


async def _audit(session: AsyncSession, actor_id: uuid.UUID, action: str, entity_type: str, entity_id: uuid.UUID, revision: int, before: Any, after: Any) -> None:
    await roy_audit.append_legacy(
        session,
        actor_id=actor_id,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        before=before,
        after=after,
        revision=revision,
    )


def _snapshot(tool: ToolDef) -> dict[str, Any]:
    return {
        "name": tool.name, "base_url": tool.base_url, "enabled": tool.enabled, "price_per_call_usd": money_str(tool.price_per_call_usd),
        "credential_id": None if tool.credential_id is None else str(tool.credential_id), "roles": list(tool.roles),
    }


async def create_tool(
    session: AsyncSession, *, actor_id: uuid.UUID, name: str, adapter: str, base_url: str, kind: str | None = None,
    auth_scheme: str | None = None, credential_id: uuid.UUID | None = None, price_per_call_usd: Decimal | None = None,
    roles: tuple[str, ...] = DEFAULT_ROLES,
) -> ToolDef:
    if not isinstance(name, str) or _NAME.fullmatch(name) is None:
        raise _invalid("name")
    if adapter not in ADAPTERS:
        raise _invalid("adapter")
    chosen = ADAPTERS[adapter]
    kind = kind or chosen.default_kind
    auth_scheme = auth_scheme or chosen.default_auth
    if kind not in KINDS:
        raise _invalid("kind")
    if auth_scheme not in AUTH_SCHEMES:
        raise _invalid("auth_scheme")
    host = derive_host(base_url)
    roles = _check_roles(list(roles))
    if await session.scalar(text("SELECT 1 FROM tool_defs WHERE name = :n"), {"n": name}):
        raise SwarmError(ErrorCode.state_conflict)
    if credential_id is not None and await session.scalar(text("SELECT 1 FROM credentials WHERE credential_id = :c"), {"c": credential_id}) is None:
        raise _invalid("credential_id", "unknown")
    tool_id = uuid.uuid4()
    await session.execute(text("""
INSERT INTO tool_defs (tool_id, name, kind, adapter, base_url, host, auth_scheme, credential_id, price_per_call_usd)
VALUES (:tool_id, :name, :kind, :adapter, :base_url, :host, :auth, :credential_id, :price)"""), {
        "tool_id": tool_id, "name": name, "kind": kind, "adapter": adapter, "base_url": base_url.rstrip("/"), "host": host,
        "auth": auth_scheme, "credential_id": credential_id, "price": price_per_call_usd})
    for role in roles:
        await session.execute(text("INSERT INTO tool_role_allow (tool_id, role) VALUES (:t, :r)"), {"t": tool_id, "r": role})
    created = await get_tool(session, tool_id)
    await _audit(session, actor_id, "tool.created", "tool_def", tool_id, created.revision, {}, _snapshot(created))
    return created


async def update_tool(
    session: AsyncSession, tool_id: uuid.UUID, *, expected_revision: int, actor_id: uuid.UUID, name: Any = UNSET, base_url: Any = UNSET,
    credential_id: Any = UNSET, price_per_call_usd: Any = UNSET, enabled: Any = UNSET, roles: Any = UNSET,
) -> ToolDef:
    current = await get_tool(session, tool_id, lock=True)
    if current.revision != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(current.revision))
    values: dict[str, Any] = {}
    if name is not UNSET and name != current.name:
        if not isinstance(name, str) or _NAME.fullmatch(name) is None:
            raise _invalid("name")
        if await session.scalar(text("SELECT 1 FROM tool_defs WHERE name = :n"), {"n": name}):
            raise SwarmError(ErrorCode.state_conflict)
        values["name"] = name
    if base_url is not UNSET and base_url.rstrip("/") != current.base_url:
        values["base_url"], values["host"] = base_url.rstrip("/"), derive_host(base_url)
    new_credential = current.credential_id
    if credential_id is not UNSET and credential_id != current.credential_id:
        if credential_id is not None and await session.scalar(text("SELECT 1 FROM credentials WHERE credential_id = :c"), {"c": credential_id}) is None:
            raise _invalid("credential_id", "unknown")
        values["credential_id"], new_credential = credential_id, credential_id
    if price_per_call_usd is not UNSET and price_per_call_usd != current.price_per_call_usd:
        values["price_per_call_usd"] = price_per_call_usd
    new_enabled = current.enabled
    if enabled is not UNSET:
        if not isinstance(enabled, bool):
            raise _invalid("enabled")
        new_enabled = enabled
        if enabled != current.enabled:
            values["enabled"] = enabled
    if new_enabled and new_credential is None:
        raise SwarmError(ErrorCode.state_conflict, "Для включения инструмента выберите ключ.")
    new_roles = current.roles if roles is UNSET else _check_roles(roles)
    if not values and new_roles == current.roles:
        return current
    if new_enabled and new_credential is not None:
        key = await credentials.get_credential(session, new_credential)
        if not key.manual_enabled:  # включение инструмента включает и его ключ — одним действием владельца, в аудите ключей
            await credentials.set_manual_enabled(
                session, new_credential, True, expected_revision=key.revision, actor_id=str(actor_id), owner_authorized=True
            )
    if values:
        sets = ", ".join(f"{k} = :{k}" for k in values)
        await session.execute(
            text(f"UPDATE tool_defs SET {sets}, revision = revision + 1, updated_at = transaction_timestamp() WHERE tool_id = :tool_id"),
            {**values, "tool_id": tool_id},
        )
    if new_roles != current.roles:
        await session.execute(text("DELETE FROM tool_role_allow WHERE tool_id = :t"), {"t": tool_id})
        for role in new_roles:
            await session.execute(text("INSERT INTO tool_role_allow (tool_id, role) VALUES (:t, :r)"), {"t": tool_id, "r": role})
        if not values:
            await session.execute(text("UPDATE tool_defs SET revision = revision + 1, updated_at = transaction_timestamp() WHERE tool_id = :t"), {"t": tool_id})
    updated = await get_tool(session, tool_id)
    await _audit(session, actor_id, "tool.updated", "tool_def", tool_id, updated.revision, _snapshot(current), _snapshot(updated))
    return updated


async def allowed_for_role(session: AsyncSession, tool_id: uuid.UUID, role: str) -> bool:
    return await session.scalar(text("SELECT 1 FROM tool_role_allow WHERE tool_id = :t AND role = :r"), {"t": tool_id, "r": role}) is not None


# ---- выбор провайдера поиска ----------------------------------------------------------------------------------------------

async def get_search_provider(session: AsyncSession) -> tuple[str, int]:
    row = (await session.execute(text("SELECT search_provider, revision FROM tool_settings WHERE singleton_id = 1"))).one_or_none()
    if row is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    return row.search_provider, row.revision


def settings_dict(provider: str, revision: int) -> dict[str, Any]:
    return {"schema_version": "0.2", "search_provider": provider, "revision": int_to_rev(revision), "options": list(SEARCH_PROVIDERS)}


async def set_search_provider(session: AsyncSession, *, provider: object, expected_revision: int, actor_id: uuid.UUID) -> tuple[str, int]:
    if provider not in SEARCH_PROVIDERS:
        raise _invalid("search_provider")
    current = (await session.execute(text("SELECT search_provider, revision FROM tool_settings WHERE singleton_id = 1 FOR UPDATE"))).one_or_none()
    if current is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    if current.revision != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(current.revision))
    if current.search_provider == provider:
        return current.search_provider, current.revision
    if provider == "parallel" and await session.scalar(text(
        "SELECT 1 FROM tool_defs WHERE adapter = 'parallel_search' AND enabled LIMIT 1"
    )) is None:
        raise SwarmError(ErrorCode.state_conflict, "Включите инструмент Parallel, чтобы выбрать его для поиска.")
    await session.execute(text(
        "UPDATE tool_settings SET search_provider = :p, revision = revision + 1, updated_at = transaction_timestamp() WHERE singleton_id = 1"
    ), {"p": provider})
    revision = current.revision + 1
    await _audit(session, actor_id, "tool_settings.changed", "tool_settings", SETTINGS_ENTITY_ID, revision,
                 {"search_provider": current.search_provider}, {"search_provider": provider})
    return provider, revision


async def search_tool(session: AsyncSession) -> ToolDef | None:
    """Включённый инструмент поиска, выбранный владельцем; `None` — используется SearXNG."""
    provider, _ = await get_search_provider(session)
    if provider != "parallel":
        return None
    found = await session.scalar(text("SELECT tool_id FROM tool_defs WHERE adapter = 'parallel_search' AND enabled ORDER BY name LIMIT 1"))
    return None if found is None else await get_tool(session, found)
