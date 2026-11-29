"""Предложенные патчи агентов (B9): хранение, просмотр и решение владельца."""

from alembic import op
from swarmdeck.core.models import patches  # noqa: F401
from swarmdeck.core.models.base import Base
from swarmdeck.db import ddl

revision = "0044"
down_revision = "0043"
branch_labels = None
depends_on = None


def upgrade() -> None:
    Base.metadata.tables["patches"].create(op.get_bind())
    ddl.grant_runtime(op, "patches", "SELECT", "INSERT", "UPDATE")


def downgrade() -> None:
    raise RuntimeError("0044 хранит решения владельца по патчам; откат только через owner-reviewed restore")
