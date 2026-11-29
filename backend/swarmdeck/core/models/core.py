"""Таблицы ядра (DB-01/DB-02): управление, задачи, запуски, квитанции команд, внешние операции.

Схема в проде создаётся миграцией (alembic/versions/0001_core.py); ограничения CHECK/частичные
индексы/триггеры живут там. Здесь — типизированное отображение для сервисов.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    SmallInteger,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base

_NOW = func.now()


class SystemControl(Base):
    """Singleton (id=1): пауза, эпохи STOP/restore, готовность dispatch."""

    __tablename__ = "system_control"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, default=1)
    system_id: Mapped[uuid.UUID] = mapped_column(Uuid, server_default=text("gen_random_uuid()"))
    paused: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    pause_reason: Mapped[str | None] = mapped_column(Text)
    stop_epoch: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    restore_epoch: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    restore_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    dispatch_ready: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class LeaderLease(Base):
    __tablename__ = "leader_leases"

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    holder_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    leader_epoch: Mapped[int] = mapped_column(BigInteger)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))


class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tasks.id"))
    root_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"))
    retry_of: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tasks.id"))
    depth: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    role: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    goal: Mapped[str] = mapped_column(Text)
    params: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    important: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    priority: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    template_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    template_revision: Mapped[int | None] = mapped_column(BigInteger)
    input_artifact_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid), server_default=text("'{}'")
    )
    child_request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid)
    state: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    resume_state: Mapped[str | None] = mapped_column(Text)
    watchdog: Mapped[str] = mapped_column(Text, server_default=text("'ok'"))
    active_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    run_epoch: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    wait_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    wait_generation: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    result_outcome: Mapped[str | None] = mapped_column(Text)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    artifact_ids: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(Uuid), server_default=text("'{}'"))
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    run_now_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    retry_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    queue_alerted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class TaskHold(Base):
    __tablename__ = "task_holds"

    hold_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"))
    kind: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)
    stop_epoch: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class TaskWait(Base):
    __tablename__ = "task_waits"

    wait_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"))
    generation: Mapped[int] = mapped_column(BigInteger)
    reason: Mapped[str] = mapped_column(Text)
    question_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    question: Mapped[str | None] = mapped_column(Text)
    choices: Mapped[list[dict[str, str]]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    answer: Mapped[dict[str, str] | None] = mapped_column(JSONB(none_as_null=True))
    completion_policy: Mapped[str | None] = mapped_column(Text)
    operation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    checkpoint_artifact_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    satisfied: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    satisfied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TaskWaitChild(Base):
    __tablename__ = "task_wait_children"

    wait_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("task_waits.wait_id"), primary_key=True)
    child_task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"), primary_key=True)


class AgentRun(Base):
    """Запуск агента и его lease (C01). `token_hash` — только auth storage, не read DTO."""

    __tablename__ = "agent_runs"

    run_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"))
    attempt_no: Mapped[int] = mapped_column(Integer)
    lease_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    holder_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(Text)
    lease_state: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    run_epoch: Mapped[int] = mapped_column(BigInteger)
    leader_epoch: Mapped[int] = mapped_column(BigInteger)
    stop_epoch: Mapped[int] = mapped_column(BigInteger)
    restore_epoch: Mapped[int] = mapped_column(BigInteger)
    policy_revision: Mapped[int] = mapped_column(BigInteger)
    capabilities: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'"))
    token_hash: Mapped[str] = mapped_column(Text)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    physical_ref: Mapped[str | None] = mapped_column(Text)
    adapter: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    prompt_bundle: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AgentName(Base):
    """Stable human-readable name for a task agent."""

    __tablename__ = "agent_names"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    name: Mapped[str] = mapped_column(Text, unique=True)
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"), unique=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("agent_runs.run_id"))
    role: Mapped[str] = mapped_column(Text)
    assigned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    previous_names: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))


class AgentCheckpoint(Base):
    """Неизменяемый checkpoint запуска (append-only)."""

    __tablename__ = "agent_checkpoints"

    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_runs.run_id"), primary_key=True)
    step_seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    checkpoint_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"))
    task_revision: Mapped[int] = mapped_column(BigInteger)
    prompt_bundle_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    adapter_digest: Mapped[str] = mapped_column(Text)
    summary_artifact_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    message_artifact_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid), server_default=text("'{}'")
    )
    completed_operation_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid), server_default=text("'{}'")
    )
    pending_operation_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid), server_default=text("'{}'")
    )
    child_task_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid), server_default=text("'{}'")
    )
    wait_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class CommandReceipt(Base):
    """C03: квитанция команды. PK включает scope, создаваемый сервером."""

    __tablename__ = "command_receipts"

    principal_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    command_kind: Mapped[str] = mapped_column(Text, primary_key=True)
    target_scope: Mapped[str] = mapped_column(Text, primary_key=True)
    command_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    request_hash: Mapped[str] = mapped_column(Text)
    hash_version: Mapped[str] = mapped_column(Text, server_default=text("'cmdhash-1'"))
    state: Mapped[str] = mapped_column(Text)
    response: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    entity_type: Mapped[str | None] = mapped_column(Text)
    entity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    operation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    pinned: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OwnerCommandRegistry(Base):
    """Один owner command ID — один kind/scope (C03)."""

    __tablename__ = "owner_command_registry"

    principal_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    command_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    command_kind: Mapped[str] = mapped_column(Text)
    target_scope: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class ExternalOperation(Base):
    """C04: журнал внешних действий. Один logical_action_key — одна операция."""

    __tablename__ = "external_operations"

    operation_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    task_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tasks.id"))
    origin_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("agent_runs.run_id"))
    workflow_scope: Mapped[str | None] = mapped_column(Text)
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    result_artifact_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    logical_action_key: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    safety: Mapped[str] = mapped_column(Text)
    arguments_hash: Mapped[str] = mapped_column(Text)
    source_revision: Mapped[int | None] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(Text)
    outcome_evidence_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    unknown_reason: Mapped[str | None] = mapped_column(Text)
    remote_idempotency_key: Mapped[str | None] = mapped_column(Text)
    remote_ref: Mapped[str | None] = mapped_column(Text)
    reconciliation_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    prepared_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class OperationAttempt(Base):
    """Один реальный сетевой/Docker/renderer вызов — одна попытка."""

    __tablename__ = "operation_attempts"

    attempt_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    operation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("external_operations.operation_id"))
    attempt_no: Mapped[int] = mapped_column(Integer)
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("agent_runs.run_id"))
    state: Mapped[str] = mapped_column(Text)
    outcome: Mapped[str | None] = mapped_column(Text)
    sent: Mapped[str] = mapped_column(Text, server_default=text("'unknown'"))
    source_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    source_revision: Mapped[int | None] = mapped_column(BigInteger)
    price_revision: Mapped[int | None] = mapped_column(BigInteger)
    reservation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    provider_request_ref: Mapped[str | None] = mapped_column(Text)
    request_hash: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    accounting_revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
