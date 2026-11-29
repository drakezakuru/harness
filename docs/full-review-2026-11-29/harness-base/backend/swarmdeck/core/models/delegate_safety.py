"""L10: квитанции остановки делегированных детей — подтверждение отмены, а не надежда на неё."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Text, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base


class DelegateCancelReceipt(Base):
    """Одна строка на (корень поддерева, запрос, узел): что запрошено, что было, что отозвано.

    Повтор `request_id` для того же поддерева не создаёт вторую квитанцию (PK). Строки неизменяемы:
    у runtime только SELECT/INSERT, UPDATE/DELETE запрещены триггером (миграция 0099)."""

    __tablename__ = "delegate_cancel_receipts"

    request_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"), primary_key=True)
    root_task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"), primary_key=True)
    parent_task_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tasks.id"))
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    reason: Mapped[str] = mapped_column(Text)
    from_state: Mapped[str] = mapped_column(Text)
    final_state: Mapped[str] = mapped_column(Text)
    revoked_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("agent_runs.run_id"))
    already_terminal: Mapped[bool] = mapped_column(Boolean)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
