"""0083: результаты прогонов harness (B1) — манифест файлов, удаления, digests и публикация.

Одна таблица `harness_results`: по строке на `AgentRun` (UNIQUE run_id). Хранит owner/node/task/run, входную
ревизию и её digest, манифест результата (канонические байты `harness.workspace_manifest`), список удалённых
путей, относительный путь опубликованных байт, маркер публикации и свидетельство (JSONB). Результат отделён от
входа: строка неизменяема (триггер), у runtime только SELECT/INSERT.

Откат: таблица удаляется только пустой — строки означают результаты работы пользователя.
"""

from alembic import op

revision = "0083"
down_revision = "0082"
branch_labels = None
depends_on = None

UPGRADE_SQL = r"""
CREATE TABLE harness_results (
    result_id          uuid PRIMARY KEY,
    owner_id           uuid NOT NULL,
    node_id            uuid NOT NULL REFERENCES roy_nodes (node_id) ON DELETE RESTRICT,
    task_id            uuid NOT NULL REFERENCES tasks (id),
    run_id             uuid NOT NULL REFERENCES agent_runs (run_id),
    input_revision     text NOT NULL,
    input_digest       text NOT NULL,
    result_digest      text NOT NULL,
    result_manifest    bytea NOT NULL,
    deleted            jsonb NOT NULL DEFAULT '[]'::jsonb,
    files_count        integer NOT NULL,
    total_bytes        bigint NOT NULL,
    remote_path        text NOT NULL,
    publication_marker text NOT NULL,
    evidence           jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_harness_results_run UNIQUE (run_id),
    CONSTRAINT ck_harness_results_input_digest CHECK (input_digest ~ '^[0-9a-f]{64}$'),
    CONSTRAINT ck_harness_results_result_digest CHECK (result_digest ~ '^[0-9a-f]{64}$'),
    CONSTRAINT ck_harness_results_counts CHECK (files_count >= 0 AND total_bytes >= 0),
    CONSTRAINT ck_harness_results_deleted CHECK (jsonb_typeof(deleted) = 'array'),
    CONSTRAINT ck_harness_results_evidence CHECK (jsonb_typeof(evidence) = 'object'),
    CONSTRAINT ck_harness_results_path CHECK (remote_path ~ '^results/[0-9a-f-]{36}/[0-9a-f-]{36}/[0-9a-f-]{36}/files$')
);
CREATE INDEX ix_harness_results_owner_task ON harness_results (owner_id, task_id);

CREATE FUNCTION swarmdeck_harness_results_guard() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    RAISE EXCEPTION 'harness results are immutable';
END
$fn$;
CREATE TRIGGER harness_results_guard BEFORE UPDATE OR DELETE ON harness_results
    FOR EACH ROW EXECUTE FUNCTION swarmdeck_harness_results_guard();

GRANT SELECT, INSERT ON harness_results TO swarmdeck_runtime;
"""

DOWNGRADE_SQL = r"""
DROP TABLE IF EXISTS harness_results CASCADE;
DROP FUNCTION IF EXISTS swarmdeck_harness_results_guard();
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.exec_driver_sql("SELECT EXISTS (SELECT 1 FROM harness_results)").scalar():
        raise RuntimeError("harness_results содержит строки: откат 0083 удалил бы результаты пользователя")
    op.execute(DOWNGRADE_SQL)
