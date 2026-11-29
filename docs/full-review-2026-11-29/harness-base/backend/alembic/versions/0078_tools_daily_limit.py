"""0078: дневной потолок на платные инструменты (Parallel, TinyFish, X).

Зачем: расход моделей ограничен `budget_guard`, а у платных инструментов потолка
не было вовсе. При фоновом поиске каждые 6 часов вызовов станет много, и
остановить их при перерасходе было нечем.

`tools_daily_limit_usd = NULL` — потолка нет (текущее поведение сохраняется).
"""

from alembic import op

revision = "0078"
down_revision = "0077"
branch_labels = None
depends_on = None

UPGRADE_SQL = """
ALTER TABLE roy_economy_settings
    ADD COLUMN IF NOT EXISTS tools_daily_limit_usd numeric(24,12);

ALTER TABLE roy_economy_settings
    DROP CONSTRAINT IF EXISTS ck_roy_economy_tools_limit;
ALTER TABLE roy_economy_settings
    ADD CONSTRAINT ck_roy_economy_tools_limit
    CHECK (tools_daily_limit_usd IS NULL OR tools_daily_limit_usd >= 0);
"""

DOWNGRADE_SQL = """
ALTER TABLE roy_economy_settings
    DROP CONSTRAINT IF EXISTS ck_roy_economy_tools_limit;
ALTER TABLE roy_economy_settings
    DROP COLUMN IF EXISTS tools_daily_limit_usd;
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    op.execute(DOWNGRADE_SQL)
