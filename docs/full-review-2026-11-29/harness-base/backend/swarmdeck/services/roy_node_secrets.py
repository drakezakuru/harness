"""Секреты по узлу: у каждого сервера свой набор, агент видит только свой узел и зоны.

Таблица `roy_node_secrets` (миграция в `migrations/`) хранит только шифротекст.
Чтение:

* владелец видит метаданные любого узла и может прочитать значение;
* агент (node-token) получает `SecretScope(actor_node_id=<свой узел>, zones=<свои зоны>)`
  и не может ни перечислить, ни прочитать секрет другого узла или чужой зоны.

В ответах и логах нет `ciphertext`, `nonce`, полного значения. Маска — последние
4 символа только для значений длиной ≥ 16 (короткое значение не раскрывается).
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.crypto import CryptoError, CryptoKeyRing
from swarmdeck.services import roy_nodes

_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_ZONE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_MASK_MIN_LENGTH = 16
_MAX_SECRET_BYTES = 64 * 1024


class SecretError(Exception):
    """Ошибка секрета; сообщение не содержит значения."""


@dataclass(frozen=True)
class SecretScope:
    """Кто читает: `actor_node_id is None` — владелец, иначе узел-агент."""

    actor_node_id: uuid.UUID | None = None
    zones: tuple[str, ...] = ()

    @property
    def is_owner(self) -> bool:
        return self.actor_node_id is None

    def allows(self, *, node_id: uuid.UUID, zone: str) -> bool:
        if self.is_owner:
            return True
        return node_id == self.actor_node_id and zone in self.zones


def validate_name(value: Any) -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value.strip()):
        raise SecretError("name: латиница/цифры, . _ -, до 64")
    return value.strip()


def validate_zone(value: Any) -> str:
    if not isinstance(value, str) or not _ZONE.fullmatch(value.strip()):
        raise SecretError("zone: латиница/цифры, _ и -, до 32")
    return value.strip()


def mask_value(raw: bytes | str) -> str:
    text_value = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    return text_value[-4:] if len(text_value) >= _MASK_MIN_LENGTH else ""


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    return str(value)


def _view(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "secret_id": str(row["secret_id"]),
        "node_id": str(row["node_id"]),
        "zone": row["zone"],
        "name": row["name"],
        "mask": row["mask"],
        "revision": int(row["revision"]),
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
    }


_METADATA = "secret_id, node_id, zone, name, mask, revision, created_at, updated_at"


async def _node_roles(session: AsyncSession, node_id: uuid.UUID) -> tuple[str, ...]:
    row = (
        await session.execute(
            text("SELECT roles FROM roy_nodes WHERE node_id = :node_id"),
            {"node_id": node_id},
        )
    ).mappings().first()
    if row is None:
        raise SecretError("узел не найден")
    return tuple(row["roles"] or ())


async def put_node_secret(
    session: AsyncSession,
    *,
    node_id: uuid.UUID | str,
    zone: str,
    name: str,
    value: bytes | str,
    keys: CryptoKeyRing,
    actor_id: uuid.UUID | str | None = None,
    scope: SecretScope | None = None,
) -> dict[str, Any]:
    viewer = scope or SecretScope()
    if not viewer.is_owner:
        raise SecretError("агент не может записывать секреты")
    node_uuid = _uuid(node_id)
    clean_name = validate_name(name)
    clean_zone = validate_zone(zone)
    raw = value.encode("utf-8") if isinstance(value, str) else bytes(value)
    if not 1 <= len(raw) <= _MAX_SECRET_BYTES:
        raise SecretError("value: пусто или больше 64 KiB")
    roles = await _node_roles(session, node_uuid)
    if clean_zone not in roles:
        raise SecretError("zone не принадлежит узлу")
    existing = (
        await session.execute(
            text(
                "SELECT revision FROM roy_node_secrets"
                " WHERE node_id = :node_id AND name = :name FOR UPDATE"
            ),
            {"node_id": node_uuid, "name": clean_name},
        )
    ).mappings().first()
    revision = int(existing["revision"]) + 1 if existing else 1
    encrypted = roy_nodes.encrypt_node_secret(
        raw, node_id=node_uuid, keys=keys, secret_version=revision
    )
    mask = mask_value(raw)
    try:
        if existing:
            row = (
                await session.execute(
                    text(
                        "UPDATE roy_node_secrets SET zone = :zone, ciphertext = :cipher,"
                        " nonce = :nonce, key_version = :key_version,"
                        " crypto_version = :crypto_version, secret_version = :secret_version,"
                        " mask = :mask, revision = :revision, updated_at = now()"
                        " WHERE node_id = :node_id AND name = :name"
                        " RETURNING " + _METADATA
                    ),
                    {
                        "zone": clean_zone,
                        "cipher": encrypted.ciphertext,
                        "nonce": encrypted.nonce,
                        "key_version": encrypted.key_version,
                        "crypto_version": encrypted.crypto_version,
                        "secret_version": revision,
                        "mask": mask,
                        "revision": revision,
                        "node_id": node_uuid,
                        "name": clean_name,
                    },
                )
            ).mappings().one()
        else:
            row = (
                await session.execute(
                    text(
                        "INSERT INTO roy_node_secrets ("
                        " secret_id, node_id, zone, name, ciphertext, nonce, key_version,"
                        " crypto_version, secret_version, mask, revision, created_by"
                        ") VALUES ("
                        " :secret_id, :node_id, :zone, :name, :cipher, :nonce, :key_version,"
                        " :crypto_version, :secret_version, :mask, :revision, :created_by"
                        ") RETURNING " + _METADATA
                    ),
                    {
                        "secret_id": uuid.uuid4(),
                        "node_id": node_uuid,
                        "zone": clean_zone,
                        "name": clean_name,
                        "cipher": encrypted.ciphertext,
                        "nonce": encrypted.nonce,
                        "key_version": encrypted.key_version,
                        "crypto_version": encrypted.crypto_version,
                        "secret_version": revision,
                        "mask": mask,
                        "revision": revision,
                        "created_by": uuid.UUID(str(actor_id)) if actor_id else None,
                    },
                )
            ).mappings().one()
    except IntegrityError:
        raise SecretError("секрет с таким именем уже есть") from None
    return _view(row)


async def list_node_secrets(
    session: AsyncSession,
    *,
    node_id: uuid.UUID | str | None = None,
    zone: str | None = None,
    scope: SecretScope | None = None,
) -> list[dict[str, Any]]:
    viewer = scope or SecretScope()
    params: dict[str, Any] = {}
    conditions: list[str] = []
    if not viewer.is_owner:
        if node_id is not None and _uuid(node_id) != viewer.actor_node_id:
            raise SecretError("секреты другого узла недоступны")
        conditions.append("node_id = :node_id")
        params["node_id"] = viewer.actor_node_id
        zones = list(viewer.zones)
        if not zones:
            return []
        conditions.append("zone = ANY(:zones)")
        params["zones"] = zones
    elif node_id is not None:
        conditions.append("node_id = :node_id")
        params["node_id"] = _uuid(node_id)
    if zone is not None:
        clean_zone = validate_zone(zone)
        if not viewer.is_owner and clean_zone not in viewer.zones:
            raise SecretError("зона недоступна")
        conditions.append("zone = :zone")
        params["zone"] = clean_zone
    where = (" WHERE " + " AND ".join(conditions)) if conditions else ""
    rows = (
        await session.execute(
            text("SELECT " + _METADATA + " FROM roy_node_secrets" + where + " ORDER BY zone, name"),
            params,
        )
    ).mappings().all()
    return [_view(row) for row in rows]


async def read_node_secret(
    session: AsyncSession,
    *,
    name: str,
    node_id: uuid.UUID | str | None = None,
    zone: str,
    keys: CryptoKeyRing,
    scope: SecretScope | None = None,
) -> dict[str, Any]:
    """Вернуть `{value, meta}`; значение — только вызывающему, не в логи."""
    viewer = scope or SecretScope()
    clean_name = validate_name(name)
    clean_zone = validate_zone(zone)
    target = _uuid(node_id) if node_id is not None else viewer.actor_node_id
    if target is None:
        raise SecretError("нужен node_id")
    if not viewer.allows(node_id=target, zone=clean_zone):
        raise SecretError("секрет другого узла или зоны недоступен")
    row = (
        await session.execute(
            text(
                "SELECT " + _METADATA + ", ciphertext, nonce, key_version, crypto_version,"
                " secret_version FROM roy_node_secrets"
                " WHERE node_id = :node_id AND name = :name AND zone = :zone"
            ),
            {"node_id": target, "name": clean_name, "zone": clean_zone},
        )
    ).mappings().first()
    if row is None:
        raise SecretError("секрет не найден")
    try:
        raw = roy_nodes.decrypt_node_secret(
            row["ciphertext"],
            row["nonce"],
            row["key_version"],
            row["crypto_version"],
            node_id=target,
            keys=keys,
            secret_version=int(row["secret_version"]),
        )
    except (roy_nodes.NodeError, CryptoError):
        raise SecretError("секрет не расшифровывается") from None
    return {"value": raw.decode("utf-8", "replace"), "meta": _view(row)}


async def delete_node_secret(
    session: AsyncSession,
    *,
    node_id: uuid.UUID | str,
    name: str,
    scope: SecretScope | None = None,
) -> dict[str, Any]:
    viewer = scope or SecretScope()
    if not viewer.is_owner:
        raise SecretError("агент не может удалять секреты")
    row = (
        await session.execute(
            text("DELETE FROM roy_node_secrets WHERE node_id = :node_id AND name = :name RETURNING " + _METADATA),
            {"node_id": _uuid(node_id), "name": validate_name(name)},
        )
    ).mappings().first()
    if row is None:
        raise SecretError("секрет не найден")
    return _view(row)


def _uuid(value: uuid.UUID | str) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        raise SecretError("некорректный идентификатор") from None