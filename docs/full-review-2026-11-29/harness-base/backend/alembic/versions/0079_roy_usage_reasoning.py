"""0079: режим «мышления» вызова в журнале расхода роя.

Зачем колонка, а не `event_key`: `event_key` — ключ идемпотентности
(`UNIQUE (source, event_key)`), и вариант в нём схлопнул бы повторный разбор
той же БД opencode, то есть потерял бы расход. Поэтому вариант — отдельная колонка.

Пусто (`NULL`) — opencode вариант не записал; тогда значение берётся из настроек
роли на момент задачи (`agent_model_settings.overrides`, ключ `reasoning`).

Колонка nullable и без DEFAULT: старые строки честно остаются «неизвестно»,
а не притворяются дефолтом `high`.
"""

from alembic import op

revision = "0079"
down_revision = "0078"
branch_labels = None
depends_on = None

UPGRADE_SQL = r"""
ALTER TABLE roy_usage_ledger ADD COLUMN IF NOT EXISTS reasoning text;
"""

DOWNGRADE_SQL = r"""
ALTER TABLE roy_usage_ledger DROP COLUMN IF EXISTS reasoning;
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    op.execute(DOWNGRADE_SQL)
