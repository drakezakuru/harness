"""Очистка журнала попыток входа и старых сессий владельца: права роли retention (читать и удалять только эти таблицы).
Рабочая роль удалять их не может — журнал попыток нельзя стереть из рабочего процесса."""

from alembic import op
from swarmdeck.db import ddl

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    ddl.grant_retention(op, "login_attempts", "SELECT", "DELETE")
    ddl.grant_retention(op, "owner_sessions", "SELECT", "DELETE")
