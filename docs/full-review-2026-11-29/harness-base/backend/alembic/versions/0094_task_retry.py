"""0094_task_retry: задержка и лимит повторной выдачи задачи после потери аренды.

Revision: 0094
Revises: 0093

Зачем. Раньше задача, потерявшая аренду (упавший воркер, исчезнувший контейнер), возвращалась
в очередь немедленно и без ограничения числа таких возвратов. Плохо падающая задача крутилась
в бесконечном цикле и жгла бюджет. Роевая очередь (`roy_control`) это уже делала правильно:
пауза 1 и 2 минуты, затем `failed`.

`retry_after` — «не выдавать раньше этого момента». Пустой у обычных задач.
`retry_count` — сколько раз задача возвращалась после потери аренды (не путать с `attempt_no`
в `agent_runs`: там номер любой попытки, включая первую).

Откат удаляет только эти два столбца.
"""
from alembic import op

revision = "0094"
down_revision = "0093"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE tasks ADD COLUMN retry_count integer NOT NULL DEFAULT 0")
    op.execute("ALTER TABLE tasks ADD COLUMN retry_after timestamptz")
    # Выборка кандидатов идёт по state + active_run_id IS NULL и сортирует по queued_at;
    # частичный индекс отсекает задачи, ждущие backoff, не читая всю таблицу.
    op.execute(
        "CREATE INDEX ix_tasks_retry_after ON tasks (retry_after) "
        "WHERE state = 'queued' AND retry_after IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_tasks_retry_after")
    op.execute("ALTER TABLE tasks DROP COLUMN IF EXISTS retry_after")
    op.execute("ALTER TABLE tasks DROP COLUMN IF EXISTS retry_count")
