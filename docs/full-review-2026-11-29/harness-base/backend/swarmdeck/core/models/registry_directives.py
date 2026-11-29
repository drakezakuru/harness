"""Run-bound registry directives; consumption is not an application acknowledgement."""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base


class RegistryDirective(Base):
    __tablename__ = "registry_directives"
    __table_args__ = (
        UniqueConstraint("owner_id", "command_id", name="uq_registry_directives_command"),
        ForeignKeyConstraint(["owner_id", "command_id"],
                             ["owner_command_registry.principal_id", "owner_command_registry.command_id"]),
    )

    directive_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    command_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    agent_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_registry.agent_id"))
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"))
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_runs.run_id"))
    run_epoch: Mapped[int] = mapped_column(BigInteger)
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
