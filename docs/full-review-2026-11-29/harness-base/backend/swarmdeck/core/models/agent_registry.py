"""agent-registry: реестр всех агентов независимо от способа запуска (архитектура РОЛИ-2026-10-17).

Одна строка = один запуск агента: bash-рой (`roy launch`), бэкенд-задача, запуск планировщика
или event-bus. Повторный запуск того же имени — новая строка (история запусков не затирается).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, Text, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base

_NOW = func.now()


class AgentRegistryEntry(Base):
    __tablename__ = "agent_registry"

    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    name: Mapped[str] = mapped_column(Text)  # человекочитаемое имя запуска (roy-p, задача «Трудяжка»…)
    role: Mapped[str] = mapped_column(Text)  # роль/задача (researcher, coder, …)
    goal: Mapped[str] = mapped_column(Text, server_default=text("''"))
    launch_method: Mapped[str] = mapped_column(Text)  # roy-bash | backend | scheduler | event-bus
    status: Mapped[str] = mapped_column(Text)  # queued | running | stopping | stopped | done | failed
    task_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)  # связь с tasks.id для backend-запусков
    node_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("roy_nodes.node_id", ondelete="SET NULL")
    )  # uuid узла из roy_nodes; NULL — не указан
    log_path: Mapped[str | None] = mapped_column(Text)  # файл живого лога (roy-bash: agent.log)
    pid: Mapped[int | None] = mapped_column(Integer)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # последний пульс
    registered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_steer_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
