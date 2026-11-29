"""0098_task_metrics: метрики завершённых задач (L8-METRICS).

Revision: 0098
Revises: 0097_dense_runtime

Одна строка на задачу при терминальном переходе (done/failed/cancelled): шаги, токены, цена,
wall-clock, доля координации, байты артефактов. Пишется и для неуспешных задач (без выжившего bias).
Неизвестные токены/цена — NULL, не выдуманный ноль. Откат: удалить таблицу; история задач не затрагивается.
"""
from alembic import op

revision = "0098"
down_revision = "0097_dense_runtime"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE TABLE task_metrics ("
        "task_id uuid PRIMARY KEY REFERENCES tasks(id), "
        "task_class text NOT NULL, role text NOT NULL, model text, "
        "mode text NOT NULL CHECK (mode IN ('single','multi')), "
        "state text NOT NULL CHECK (state IN ('done','failed','cancelled')), "
        "outcome text, "
        "first_attempt boolean NOT NULL, "
        "retries integer NOT NULL DEFAULT 0 CHECK (retries >= 0), "
        "steps integer NOT NULL DEFAULT 0 CHECK (steps >= 0), "
        "tokens_in bigint, tokens_out bigint, "
        "cost_usd numeric(24,12), cost_known boolean NOT NULL DEFAULT false, "
        "usage_calls integer NOT NULL DEFAULT 0 CHECK (usage_calls >= 0), "
        "wall_clock_sec double precision NOT NULL CHECK (wall_clock_sec >= 0), "
        "coordination_sec double precision NOT NULL CHECK (coordination_sec >= 0), "
        "artifact_bytes bigint NOT NULL DEFAULT 0 CHECK (artifact_bytes >= 0), "
        "children integer NOT NULL DEFAULT 0 CHECK (children >= 0), "
        "recorded_at timestamptz NOT NULL DEFAULT now())"
    )
    op.execute("CREATE INDEX ix_task_metrics_class_time ON task_metrics (task_class, recorded_at)")
    op.execute("CREATE INDEX ix_task_metrics_model_time ON task_metrics (model, recorded_at)")
    op.execute("CREATE INDEX ix_task_metrics_class_mode ON task_metrics (task_class, mode)")
    op.execute("GRANT SELECT, INSERT ON task_metrics TO swarmdeck_runtime")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS task_metrics")
