"""Агент-центричный список: воркеры (agent_registry) и задачи, группы рой/задача/роль, upstream и health."""

from __future__ import annotations

import uuid
from collections import defaultdict
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.services import roles
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time, int_to_rev

GROUPS = ("swarm", "task", "role")
ACTIVE_STATES = ("queued", "starting", "running", "waiting", "paused")
LIMIT = 300


def upstream_of(model_ref: str | None, default_ref: str | None, registry_available: bool) -> dict[str, Any]:
    ref = model_ref or default_ref
    provider = ref.split("/", 1)[0] if ref and "/" in ref else None
    return {"model": ref, "provider": provider, "health": "ok" if registry_available else "unknown"}


def group_items(items: list[dict[str, Any]], group: str) -> list[dict[str, Any]]:
    if group not in GROUPS:
        raise SwarmError(ErrorCode.validation_error)

    def key(item: dict[str, Any]) -> str:
        if group == "role":
            return item["role"]
        if group == "task":
            return item["root_task_id"]
        return item["launch_method"] or "backend"

    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        buckets[key(item)].append(item)
    return [{"key": k, "count": len(v), "items": v} for k, v in sorted(buckets.items())]


async def list_agents(
    session: AsyncSession, *, group: str, project_id: uuid.UUID | None, default_ref: str | None, registry_available: bool,
    viewer: uuid.UUID | None = None,
) -> dict[str, Any]:
    if group not in GROUPS:
        raise SwarmError(ErrorCode.validation_error)
    rows = (await session.execute(text(
        "SELECT t.id, t.root_id, t.role, t.state, t.goal, t.created_by, t.params, t.updated_at, t.revision, "
        "r.agent_id, r.name, r.launch_method, r.status AS worker_status, r.heartbeat_at "
        "FROM tasks t LEFT JOIN agent_registry r ON r.task_id = t.id "
        "WHERE t.state = ANY(:active) AND (CAST(:p AS text) IS NULL OR t.params->>'project_id' = CAST(:p AS text)) "
        "ORDER BY t.updated_at DESC LIMIT :n"
    ), {"active": list(ACTIVE_STATES), "p": str(project_id) if project_id else None, "n": LIMIT})).all()
    items = [{
        "task_id": str(r.id), "root_task_id": str(r.root_id), "role": r.role, "state": r.state,
        "goal": r.goal[:200], "author_id": str(r.created_by),
        "project_id": (r.params or {}).get("project_id"),
        "worker": None if r.agent_id is None else {
            "agent_id": str(r.agent_id), "name": r.name, "status": r.worker_status,
            "heartbeat_at": format_time(r.heartbeat_at) if r.heartbeat_at else None,
        },
        "launch_method": r.launch_method,
        "upstream": upstream_of((r.params or {}).get("model"), default_ref, registry_available),
        "updated_at": format_time(r.updated_at), "revision": int_to_rev(r.revision),
        "can_pause": r.state in ("running", "waiting", "queued"),
        "can_stop": True,
    } for r in rows]
    if viewer is not None and roles.enabled():
        items = [
            i if i["author_id"] == str(viewer) else {**i, "goal": "", "worker": None, "can_pause": False, "can_stop": False, "foreign": True}
            for i in items
        ]
    return {"schema_version": "0.2", "group": group, "groups": group_items(items, group), "total": len(items)}
