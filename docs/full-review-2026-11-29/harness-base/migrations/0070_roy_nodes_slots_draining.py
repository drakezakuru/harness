"""Слоты узла и draining для очереди роя (P17/P18).

Положить в `backend/alembic/versions/0070_roy_nodes_slots_draining.py` (имя файла и
revision могут быть изменены интегратором, если номер 0070 уже занят: тогда заменить
`revision`/`down_revision` на актуальные и сохранить тело).

`active_slots` — резерв слотов, который claim берёт под блокировкой строки `roy_nodes`.
`draining` — новые claim'ы узла отклоняются (`node_draining`), активные задачи живут.

Идемпотентно: ADD COLUMN IF NOT EXISTS; backfill считает уже активные задачи, чтобы
после миграции счётчик совпадал с реальностью.
"""

from alembic import op

revision = "0070"
down_revision = "0069"
branch_labels = None
depends_on = None


UPGRADE_SQL = """
ALTER TABLE roy_nodes
    ADD COLUMN IF NOT EXISTS active_slots integer NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS draining boolean NOT NULL DEFAULT false;

UPDATE roy_nodes AS n
SET active_slots = COALESCE((
    SELECT count(*)
    FROM roy_job_specs AS s
    JOIN tasks AS t ON t.id = s.task_id
    WHERE s.claimed_by_node_id = n.node_id
      AND t.state IN ('starting', 'running')
), 0);
"""

DOWNGRADE_SQL = """
ALTER TABLE roy_nodes
    DROP COLUMN IF EXISTS active_slots,
    DROP COLUMN IF EXISTS draining;
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    op.execute(DOWNGRADE_SQL)