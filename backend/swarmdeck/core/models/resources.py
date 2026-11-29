"""Таблицы C14 (готовность сети) и C12 (ресурсные lease'ы)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    DateTime,
    FetchedValue,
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


class HostContext(Base):
    """Singleton (id=1): чего ждём от хоста сейчас. Любое расхождение с записью готовности делает её недействительной."""

    __tablename__ = "host_context"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, default=1)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    environment: Mapped[str] = mapped_column(Text, server_default=text("'unset'"))
    boot_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    network_generation: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    policy_digest: Mapped[str | None] = mapped_column(Text)
    docker_backend: Mapped[str | None] = mapped_column(Text)
    required_flows: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    readiness_ttl_ms: Mapped[int] = mapped_column(Integer, server_default=text("30000"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class NetworkReadinessRow(Base):
    __tablename__ = "network_readiness"

    readiness_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, server_default=FetchedValue())  # порядок записей: «последняя главнее»
    flows_digest: Mapped[str] = mapped_column(Text)
    environment: Mapped[str] = mapped_column(Text)
    boot_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    restore_epoch: Mapped[int] = mapped_column(BigInteger)
    network_generation: Mapped[int] = mapped_column(BigInteger)
    policy_digest: Mapped[str] = mapped_column(Text)
    docker_backend: Mapped[str] = mapped_column(Text)
    resource_profile_revision: Mapped[int] = mapped_column(BigInteger)
    ipv4: Mapped[str] = mapped_column(Text)
    ipv6: Mapped[str] = mapped_column(Text)
    flow_results: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(Text)
    limitations: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'"))


class ResourceProfile(Base):
    """Singleton (id=1): потолки пула, размер executor по умолчанию, срок годности метрик и lease'а."""

    __tablename__ = "resource_profile"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, default=1)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    configured: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    ram_bytes: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    cpu_millicores: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    pids: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    disk_bytes: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    inodes: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    executor_ram_bytes: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    executor_cpu_millicores: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    executor_pids: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    executor_disk_bytes: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    executor_inodes: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    metrics_max_age_ms: Mapped[int] = mapped_column(Integer, server_default=text("5000"))
    lease_ttl_ms: Mapped[int] = mapped_column(Integer, server_default=text("120000"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class ResourceMetrics(Base):
    """Singleton (id=1): последние измерения свободных ресурсов хоста; NULL — неизвестно (не ноль и не «свободно»)."""

    __tablename__ = "resource_metrics"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, default=1)
    measured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ram_free_bytes: Mapped[int | None] = mapped_column(BigInteger)
    cpu_free_millicores: Mapped[int | None] = mapped_column(BigInteger)
    pids_free: Mapped[int | None] = mapped_column(BigInteger)
    disk_free_bytes: Mapped[int | None] = mapped_column(BigInteger)
    inodes_free: Mapped[int | None] = mapped_column(BigInteger)


class ResourceSharedBase(Base):
    __tablename__ = "resource_shared_bases"

    shared_base_ref: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    ram_bytes: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    disk_bytes: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    inodes: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class ResourceLeaseRow(Base):
    __tablename__ = "resource_leases"

    resource_lease_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    task_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tasks.id"))
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("agent_runs.run_id"))
    kind: Mapped[str] = mapped_column(Text)
    profile_revision: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(Text)
    ram_bytes: Mapped[int] = mapped_column(BigInteger)
    cpu_millicores: Mapped[int] = mapped_column(BigInteger)
    pids: Mapped[int] = mapped_column(BigInteger)
    disk_bytes: Mapped[int] = mapped_column(BigInteger)
    inodes: Mapped[int] = mapped_column(BigInteger)
    shared_base_ref: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("resource_shared_bases.shared_base_ref"))
    physical_ref: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    measured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    release_ack_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
