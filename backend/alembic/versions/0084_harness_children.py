"""0084: долговечные дети harness (B2) — соответствие spawn-ключ → задача и состояние доставки результата.

`harness_children`: по строке на настоящую задачу-ребёнка; естественный ключ spawn-операции — (root, parent, spawn_key),
повтор после падения не создаёт второй задачи. `harness_child_deliveries`: по строке на (ребёнок, запуск ребёнка) —
какому запуску родителя результат этого попытки отдан. Обе таблицы неизменяемы (триггер), у runtime только SELECT/INSERT.
Авторитет очереди остаётся у `tasks`; здесь только связи и квитанции.

Откат: таблицы удаляются только пустые — строки означают порождённую пользовательскую работу.
"""

from alembic import op

revision = "0084"
down_revision = "0083"
branch_labels = None
depends_on = None

UPGRADE_SQL = r"""
CREATE TABLE harness_children (
    child_task_id     uuid PRIMARY KEY REFERENCES tasks (id),
    owner_id          uuid NOT NULL,
    root_task_id      uuid NOT NULL REFERENCES tasks (id),
    parent_task_id    uuid NOT NULL REFERENCES tasks (id),
    spawn_key         text NOT NULL,
    parent_run_id     uuid NOT NULL REFERENCES agent_runs (run_id),
    parent_attempt_no integer NOT NULL,
    child_request_id  uuid NOT NULL,
    role              text NOT NULL,
    goal              text NOT NULL,
    created_at        timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_harness_children_spawn UNIQUE (root_task_id, parent_task_id, spawn_key),
    CONSTRAINT ck_harness_children_key CHECK (spawn_key ~ '^[A-Za-z0-9_.-]{1,64}$'),
    CONSTRAINT ck_harness_children_attempt CHECK (parent_attempt_no >= 1)
);
CREATE INDEX ix_harness_children_parent ON harness_children (parent_task_id);

CREATE TABLE harness_child_deliveries (
    child_task_id  uuid NOT NULL REFERENCES harness_children (child_task_id),
    child_run_id   uuid NOT NULL REFERENCES agent_runs (run_id),
    parent_task_id uuid NOT NULL REFERENCES tasks (id),
    parent_run_id  uuid NOT NULL REFERENCES agent_runs (run_id),
    attempt_no     integer NOT NULL,
    outcome        text NOT NULL,
    delivered_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (child_task_id, child_run_id),
    CONSTRAINT ck_harness_child_deliveries_attempt CHECK (attempt_no >= 1)
);

CREATE FUNCTION swarmdeck_harness_children_guard() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    RAISE EXCEPTION 'harness children records are immutable';
END
$fn$;
CREATE TRIGGER harness_children_guard BEFORE UPDATE OR DELETE ON harness_children
    FOR EACH ROW EXECUTE FUNCTION swarmdeck_harness_children_guard();
CREATE TRIGGER harness_child_deliveries_guard BEFORE UPDATE OR DELETE ON harness_child_deliveries
    FOR EACH ROW EXECUTE FUNCTION swarmdeck_harness_children_guard();

GRANT SELECT, INSERT ON harness_children, harness_child_deliveries TO swarmdeck_runtime;
"""

DOWNGRADE_SQL = r"""
DROP TABLE IF EXISTS harness_child_deliveries CASCADE;
DROP TABLE IF EXISTS harness_children CASCADE;
DROP FUNCTION IF EXISTS swarmdeck_harness_children_guard();
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.exec_driver_sql("SELECT EXISTS (SELECT 1 FROM harness_children)").scalar():
        raise RuntimeError("harness_children содержит строки: откат 0084 удалил бы порождённую работу пользователя")
    op.execute(DOWNGRADE_SQL)
