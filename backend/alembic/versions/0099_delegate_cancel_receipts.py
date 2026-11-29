"""0099_delegate_cancel_receipts: квитанции остановки делегированных детей (L10).

`delegate_cancel_receipts`: по строке на (корень поддерева, запрос, узел) — чем подтверждена отмена:
исходное состояние, итоговое, отозванный запуск. Повтор того же запроса идемпотентен (PK).
Таблица неизменяема (триггер), у runtime только SELECT/INSERT. Авторитет состояния задачи остаётся у `tasks`.

Откат: таблица удаляется только пустой — строки означают подтверждённые остановки пользовательской работы.
"""

from alembic import op

revision = "0099"
down_revision = "0098"
branch_labels = None
depends_on = None

UPGRADE_SQL = r"""
CREATE TABLE delegate_cancel_receipts (
    request_id       uuid NOT NULL,
    task_id          uuid NOT NULL REFERENCES tasks (id),
    root_task_id     uuid NOT NULL REFERENCES tasks (id),
    parent_task_id   uuid REFERENCES tasks (id),
    owner_id         uuid NOT NULL,
    reason           text NOT NULL,
    from_state       text NOT NULL,
    final_state      text NOT NULL,
    revoked_run_id   uuid REFERENCES agent_runs (run_id),
    already_terminal boolean NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (root_task_id, request_id, task_id)
);
CREATE INDEX ix_delegate_cancel_receipts_root ON delegate_cancel_receipts (root_task_id, created_at);

CREATE FUNCTION swarmdeck_delegate_cancel_receipts_guard() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    RAISE EXCEPTION 'delegate cancel receipts are immutable';
END
$fn$;
CREATE TRIGGER delegate_cancel_receipts_guard BEFORE UPDATE OR DELETE ON delegate_cancel_receipts
    FOR EACH ROW EXECUTE FUNCTION swarmdeck_delegate_cancel_receipts_guard();

GRANT SELECT, INSERT ON delegate_cancel_receipts TO swarmdeck_runtime;
"""

DOWNGRADE_SQL = r"""
DROP TABLE IF EXISTS delegate_cancel_receipts CASCADE;
DROP FUNCTION IF EXISTS swarmdeck_delegate_cancel_receipts_guard();
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.exec_driver_sql("SELECT EXISTS (SELECT 1 FROM delegate_cancel_receipts)").scalar():
        raise RuntimeError("delegate_cancel_receipts содержит строки: откат 0099 удалил бы подтверждения остановки")
    op.execute(DOWNGRADE_SQL)
