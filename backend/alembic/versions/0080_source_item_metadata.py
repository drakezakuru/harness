"""0080: метаданные элемента источника — заголовок, ссылка, краткий текст.

Зачем. В `source_items` лежали только `remote_item_id` и хеш: строка «10390341» ничего
не говорит владельцу, поэтому лента отдавала источник пустым (`findings_feed._sources`
возвращал `[]` с пояснением «показывать нечего»). Сканеры при этом знали заголовок и
ссылку, но им некуда было их положить.

Колонки nullable: старые 1810 строк остаются как были, без выдуманных значений.
"""

from alembic import op

revision = "0080"
down_revision = "0079"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE source_items ADD COLUMN IF NOT EXISTS title text")
    op.execute("ALTER TABLE source_items ADD COLUMN IF NOT EXISTS url text")
    op.execute("ALTER TABLE source_items ADD COLUMN IF NOT EXISTS excerpt text")


def downgrade() -> None:
    op.execute("ALTER TABLE source_items DROP COLUMN IF EXISTS excerpt")
    op.execute("ALTER TABLE source_items DROP COLUMN IF EXISTS url")
    op.execute("ALTER TABLE source_items DROP COLUMN IF EXISTS title")
