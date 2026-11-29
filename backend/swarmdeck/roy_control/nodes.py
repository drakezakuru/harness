"""Узлы роя: регистрация, node-token, метрики, список для панели."""

from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.core import Task
from swarmdeck.core.models.roy_control import RoyJobSpec, RoyNode, RoyNodeMetrics
from swarmdeck.services.common import database_errors, db_now
from swarmdeck.wire.errors import ErrorCode, SwarmError

MAX_NAME = 64
MAX_HOST = 255
MAX_API = 500
HEALTH_FAILURE_LIMIT = 3
_TOKEN_BYTES = 32


@dataclass(frozen=True)
class NodeContext:
    node_id: uuid.UUID
    name: str
    roles: tuple[str, ...]
    max_agents: int
    max_light_agents: int = 0


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _text(value: Any, *, limit: int) -> str:
    if not isinstance(value, str):
        raise SwarmError(ErrorCode.validation_error)
    value = value.strip()
    if not value or len(value) > limit:
        raise SwarmError(ErrorCode.validation_error)
    return value


def _view(row: RoyNode, metrics: RoyNodeMetrics | None = None, queued: int = 0) -> dict[str, Any]:
    return {
        "node_id": str(row.node_id),
        "name": row.name,
        "host": row.host,
        "api_base": row.api_base,
        "roles": list(row.roles),
        "max_agents": row.max_agents,
        "active_slots": row.active_slots,
        "max_light_agents": row.max_light_agents,
        "active_light_slots": row.active_light_slots,
        "draining": row.draining,
        "enabled": row.enabled,
        "last_seen_at": None if row.last_seen_at is None else row.last_seen_at.isoformat(),
        "health_failures": row.health_failures,
        "owner_id": None if row.owner_id is None else str(row.owner_id),
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
        "revision": str(row.revision),
        "queued_jobs": queued,
        "metrics": None
        if metrics is None
        else {
            "at": metrics.at.isoformat(),
            "load1": metrics.load1,
            "load5": metrics.load5,
            "ram_free_mb": metrics.ram_free_mb,
            "ram_total_mb": metrics.ram_total_mb,
            "disk_free_gb": metrics.disk_free_gb,
            "agents_running": metrics.agents_running,
            "agents_max": metrics.agents_max,
        },
    }


@database_errors
async def register(
    session: AsyncSession,
    *,
    name: Any,
    host: Any = "",
    api_base: Any = "",
    roles: list[str] | None = None,
    max_agents: int = 1,
    max_light_agents: int = 0,
    draining: bool = False,
    enabled: bool = True,
    owner_id: uuid.UUID | None = None,
) -> tuple[dict[str, Any], str]:
    """Создать узел; plaintext-токен возвращается один раз и в БД не сохраняется."""
    node_name = _text(name, limit=MAX_NAME)
    if not isinstance(host, str) or len(host) > MAX_HOST:
        raise SwarmError(ErrorCode.validation_error)
    if not isinstance(api_base, str) or len(api_base) > MAX_API:
        raise SwarmError(ErrorCode.validation_error)
    if type(max_agents) is not int or not 1 <= max_agents <= 64:
        raise SwarmError(ErrorCode.validation_error)
    if type(max_light_agents) is not int or not 0 <= max_light_agents <= 1024:
        raise SwarmError(ErrorCode.validation_error)
    normalized_roles = sorted({_text(role, limit=32) for role in (roles or ["swarmdeck"])})
    token = secrets.token_urlsafe(_TOKEN_BYTES)
    now = await db_now(session)
    row = RoyNode(
        node_id=uuid.uuid4(),
        name=node_name,
        host=host.strip(),
        api_base=api_base.strip(),
        roles=normalized_roles,
        max_agents=max_agents,
        active_slots=0,
        max_light_agents=max_light_agents,
        active_light_slots=0,
        draining=draining,
        enabled=enabled,
        token_hash=_hash_token(token),
        token_issued_at=now,
        owner_id=owner_id,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    await session.flush()
    return _view(row), token


@database_errors
async def rotate_token(session: AsyncSession, node_id: uuid.UUID) -> tuple[dict[str, Any], str]:
    row = await session.scalar(select(RoyNode).where(RoyNode.node_id == node_id).with_for_update())
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    token = secrets.token_urlsafe(_TOKEN_BYTES)
    row.token_hash = _hash_token(token)
    row.token_issued_at = await db_now(session)
    row.revision += 1
    row.updated_at = row.token_issued_at
    await session.flush()
    return _view(row), token


@database_errors
async def set_draining(session: AsyncSession, node_id: uuid.UUID, draining: bool) -> dict[str, Any]:
    """Draining: новые claim'ы не берутся, уже запущенные задачи живут до завершения."""
    if not isinstance(draining, bool):
        raise SwarmError(ErrorCode.validation_error)
    row = await get(session, node_id, lock=True)
    row.draining = draining
    row.revision += 1
    row.updated_at = await db_now(session)
    await session.flush()
    return _view(row)


@database_errors
async def authenticate(session: AsyncSession, token: str) -> NodeContext:
    if not token or len(token) > 512:
        raise SwarmError(ErrorCode.unauthenticated)
    row = await session.scalar(select(RoyNode).where(RoyNode.token_hash == _hash_token(token)))
    if row is None or not secrets.compare_digest(row.token_hash, _hash_token(token)):
        raise SwarmError(ErrorCode.unauthenticated)
    if not row.enabled:
        raise SwarmError(ErrorCode.forbidden)
    return NodeContext(
        node_id=row.node_id,
        name=row.name,
        roles=tuple(row.roles),
        max_agents=row.max_agents,
        max_light_agents=row.max_light_agents,
    )


async def get(session: AsyncSession, node_id: uuid.UUID, *, lock: bool = False) -> RoyNode:
    stmt = select(RoyNode).where(RoyNode.node_id == node_id)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    row = await session.scalar(stmt)
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return row


@database_errors
async def record_metrics(
    session: AsyncSession,
    *,
    node_id: uuid.UUID,
    load1: float = 0.0,
    load5: float = 0.0,
    ram_free_mb: int = 0,
    ram_total_mb: int = 0,
    disk_free_gb: float = 0.0,
    agents_running: int = 0,
    agents_max: int = 0,
) -> dict[str, Any]:
    if min(load1, load5, disk_free_gb) < 0 or min(ram_free_mb, ram_total_mb, agents_running, agents_max) < 0:
        raise SwarmError(ErrorCode.validation_error)
    node = await get(session, node_id, lock=True)
    now = await db_now(session)
    row = RoyNodeMetrics(
        node_id=node_id,
        at=now,
        load1=float(load1),
        load5=float(load5),
        ram_free_mb=int(ram_free_mb),
        ram_total_mb=int(ram_total_mb),
        disk_free_gb=float(disk_free_gb),
        agents_running=int(agents_running),
        agents_max=int(agents_max),
    )
    session.add(row)
    node.last_seen_at = now
    node.health_failures = 0
    node.updated_at = now
    await session.flush()
    return _view(node, row)


@database_errors
async def mark_failure(session: AsyncSession, node_id: uuid.UUID) -> dict[str, Any]:
    node = await get(session, node_id, lock=True)
    node.health_failures += 1
    if node.health_failures >= HEALTH_FAILURE_LIMIT:
        node.enabled = False  # авто-отключение после 3 сбоев подряд (решение 100)
    node.updated_at = await db_now(session)
    await session.flush()
    return _view(node)


async def latest_metrics(session: AsyncSession, node_id: uuid.UUID) -> RoyNodeMetrics | None:
    return await session.scalar(
        select(RoyNodeMetrics)
        .where(RoyNodeMetrics.node_id == node_id)
        .order_by(RoyNodeMetrics.at.desc(), RoyNodeMetrics.metric_id.desc())
        .limit(1)
    )


async def queued_for_node(session: AsyncSession, node: RoyNode) -> int:
    statement = (
        select(func.count())
        .select_from(Task)
        .join(RoyJobSpec, RoyJobSpec.task_id == Task.id)
        .where(
            Task.state == "queued",
            (RoyJobSpec.node_pin == node.node_id)
            | ((RoyJobSpec.node_pin.is_(None)) & (RoyJobSpec.zone.in_(list(node.roles)))),
        )
    )
    return int((await session.scalar(statement)) or 0)


async def list_nodes(session: AsyncSession) -> list[dict[str, Any]]:
    rows = (await session.scalars(select(RoyNode).order_by(RoyNode.name))).all()
    result = []
    for row in rows:
        result.append(
            _view(row, await latest_metrics(session, row.node_id), await queued_for_node(session, row))
        )
    return result


def human_age(value: datetime | None, *, now: datetime) -> int | None:
    if value is None:
        return None
    return max(0, int((now - value).total_seconds()))