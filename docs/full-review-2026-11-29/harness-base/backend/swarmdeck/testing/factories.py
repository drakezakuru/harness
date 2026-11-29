"""Фабрики тестовых строк (сырой SQL, без сервисов): задача, запуск, операция, попытка.

Идентификаторы только синтетические. Работают в транзакции вызывающего (`AsyncConnection`).
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection


def digest(label: str = "") -> str:
    return "sha256:" + hashlib.sha256((label or secrets.token_hex(8)).encode()).hexdigest()


async def _insert(conn: AsyncConnection, table: str, values: dict[str, Any]) -> None:
    cols = ", ".join(values)
    marks = ", ".join(f":{k}" for k in values)
    await conn.execute(text(f"INSERT INTO {table} ({cols}) VALUES ({marks})"), values)


async def make_task(conn: AsyncConnection, **kw: Any) -> uuid.UUID:
    task_id = kw.pop("id", None) or uuid.uuid4()
    parent_id = kw.get("parent_id")
    values: dict[str, Any] = {
        "id": task_id,
        "root_id": kw.pop("root_id", task_id),
        "role": "researcher",
        "source": "owner",
        "goal": "тестовая задача",
        "created_by": uuid.uuid4(),
        "state": "queued",
        **kw,
    }
    if parent_id is not None:
        values.setdefault("depth", 1)
        if values["root_id"] == task_id:
            raise ValueError("для дочерней задачи нужен root_id родителя")
    await _insert(conn, "tasks", values)
    return task_id


async def make_run(
    conn: AsyncConnection,
    task_id: uuid.UUID,
    *,
    attempt_no: int = 1,
    status: str = "running",
    lease_state: str = "active",
    ttl_seconds: int = 60,
    **kw: Any,
) -> uuid.UUID:
    run_id = kw.pop("run_id", None) or uuid.uuid4()
    values: dict[str, Any] = {
        "run_id": run_id,
        "task_id": task_id,
        "attempt_no": attempt_no,
        "lease_id": uuid.uuid4(),
        "holder_id": uuid.uuid4(),
        "status": status,
        "lease_state": lease_state,
        "run_epoch": attempt_no,
        "leader_epoch": 1,
        "stop_epoch": 0,
        "restore_epoch": 0,
        "policy_revision": 1,
        "token_hash": digest(),
        **kw,
    }
    await conn.execute(
        text(
            "INSERT INTO agent_runs (run_id, task_id, attempt_no, lease_id, holder_id, status, "
            "lease_state, run_epoch, leader_epoch, stop_epoch, restore_epoch, policy_revision, "
            "token_hash, expires_at) VALUES (:run_id, :task_id, :attempt_no, :lease_id, :holder_id, "
            ":status, :lease_state, :run_epoch, :leader_epoch, :stop_epoch, :restore_epoch, "
            ":policy_revision, :token_hash, now() + make_interval(secs => :ttl))"
        ),
        {**values, "ttl": ttl_seconds},
    )
    return run_id


async def make_operation(
    conn: AsyncConnection,
    *,
    task_id: uuid.UUID | None = None,
    kind: str = "llm",
    safety: str = "read_only",
    state: str = "prepared",
    key: str | None = None,
    **kw: Any,
) -> uuid.UUID:
    operation_id = kw.pop("operation_id", None) or uuid.uuid4()
    values: dict[str, Any] = {
        "operation_id": operation_id,
        "task_id": task_id,
        "logical_action_key": key or f"action:{uuid.uuid4()}",
        "kind": kind,
        "safety": safety,
        "arguments_hash": digest(),
        "state": state,
        **kw,
    }
    if task_id is None:
        values.setdefault("workflow_scope", "test-workflow")
    if state == "unknown":
        values.setdefault("unknown_reason", "тест")
    await _insert(conn, "external_operations", values)
    return operation_id


async def make_attempt(
    conn: AsyncConnection,
    operation_id: uuid.UUID,
    *,
    attempt_no: int = 1,
    state: str = "prepared",
    **kw: Any,
) -> uuid.UUID:
    attempt_id = kw.pop("attempt_id", None) or uuid.uuid4()
    values: dict[str, Any] = {
        "attempt_id": attempt_id,
        "operation_id": operation_id,
        "attempt_no": attempt_no,
        "state": state,
        **kw,
    }
    await _insert(conn, "operation_attempts", values)
    return attempt_id
