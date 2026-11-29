"""0086: операции harness на сервере (A3) — worker, проверочные пресеты, cleanup — и бессрочное снятие ревизий.

`harness_operations`: по строке на команду владельца. `queued` = принято, эффекта ещё нет; `running` держит lease исполнителя
(fence `claim_token`); `completed/failed` — итог с доказательствами (наблюдение, exit status, ссылки на stdout/stderr, артефакты);
`unknown` — исход не установлен (может стать completed/failed только по новому наблюдению). Параллельные одинаковые команды
схлопываются частичным уникальным индексом по `coalesce_key` среди открытых; второе исполнение одного preview запрещено индексом.
`harness_revision_retirements`: ревизия, убранная cleanup, больше не принимается как вход (`lock_active_revision`); неизменяема.

Права runtime: operations SELECT/INSERT/UPDATE, retirements SELECT/INSERT. Строки не удаляются (журнал действий владельца).
Откат: таблицы удаляются только пустые — строки означают историю операций и снятые ревизии.
"""

from alembic import op

revision = "0086"
down_revision = "0085"
branch_labels = None
depends_on = None

UPGRADE_SQL = r"""
CREATE TABLE harness_operations (
    operation_id     uuid PRIMARY KEY,
    owner_id         uuid NOT NULL,
    node_id          uuid NOT NULL REFERENCES roy_nodes (node_id) ON DELETE RESTRICT,
    command_id       uuid NOT NULL,
    kind             text NOT NULL,
    state            text NOT NULL DEFAULT 'queued',
    revision         bigint NOT NULL DEFAULT 1,
    coalesce_key     text,
    preview_id       uuid REFERENCES harness_operations (operation_id) ON DELETE RESTRICT,
    workspace_revision text,
    source_run_id    uuid,
    input_digest     text,
    cwd_ref          text,
    argv             jsonb NOT NULL DEFAULT '[]'::jsonb,
    deadline_s       integer,
    observation      jsonb NOT NULL DEFAULT '{}'::jsonb,
    stdout_ref       text,
    stderr_ref       text,
    artifacts        jsonb NOT NULL DEFAULT '[]'::jsonb,
    exit_status      integer,
    error_code       text,
    attempts         integer NOT NULL DEFAULT 0,
    retry_evidence   jsonb NOT NULL DEFAULT '[]'::jsonb,
    claim_token      uuid,
    lease_until      timestamptz,
    expires_at       timestamptz,
    queued_at        timestamptz NOT NULL DEFAULT now(),
    started_at       timestamptz,
    finished_at      timestamptz,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_harness_operations_command UNIQUE (owner_id, command_id),
    CONSTRAINT ck_harness_operations_kind CHECK (kind IN (
        'worker.start', 'worker.stop', 'worker.restart',
        'check.pytest', 'check.typecheck', 'check.test', 'check.build', 'check.git-status', 'check.git-diff',
        'cleanup.preview', 'cleanup.execute')),
    CONSTRAINT ck_harness_operations_state CHECK (state IN ('queued', 'running', 'completed', 'failed', 'unknown')),
    CONSTRAINT ck_harness_operations_revision CHECK (revision >= 1 AND attempts >= 0),
    CONSTRAINT ck_harness_operations_error CHECK (error_code IS NULL OR error_code ~ '^[a-z0-9_.:-]{1,80}$'),
    CONSTRAINT ck_harness_operations_deadline CHECK (deadline_s IS NULL OR deadline_s BETWEEN 1 AND 3600),
    CONSTRAINT ck_harness_operations_digest CHECK (input_digest IS NULL OR input_digest ~ '^[0-9a-f]{64}$'),
    CONSTRAINT ck_harness_operations_running CHECK (state <> 'running' OR (claim_token IS NOT NULL AND lease_until IS NOT NULL)),
    CONSTRAINT ck_harness_operations_final CHECK (state NOT IN ('completed', 'failed', 'unknown') OR finished_at IS NOT NULL),
    CONSTRAINT ck_harness_operations_failed CHECK (state <> 'failed' OR error_code IS NOT NULL),
    CONSTRAINT ck_harness_operations_execute CHECK ((kind = 'cleanup.execute') = (preview_id IS NOT NULL)),
    CONSTRAINT ck_harness_operations_check CHECK (
        (kind LIKE 'check.%') = (workspace_revision IS NOT NULL AND input_digest IS NOT NULL AND cwd_ref IS NOT NULL))
);
CREATE UNIQUE INDEX uq_harness_operations_open ON harness_operations (coalesce_key)
    WHERE state IN ('queued', 'running') AND coalesce_key IS NOT NULL;
CREATE UNIQUE INDEX uq_harness_operations_preview_once ON harness_operations (preview_id)
    WHERE kind = 'cleanup.execute';
CREATE INDEX ix_harness_operations_queue ON harness_operations (queued_at) WHERE state IN ('queued', 'running');
CREATE INDEX ix_harness_operations_owner_node ON harness_operations (owner_id, node_id, created_at DESC);
CREATE INDEX ix_harness_operations_revision ON harness_operations (workspace_revision)
    WHERE workspace_revision IS NOT NULL AND state IN ('queued', 'running');

CREATE FUNCTION swarmdeck_harness_operation_guard() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    IF NEW.operation_id IS DISTINCT FROM OLD.operation_id
       OR NEW.owner_id IS DISTINCT FROM OLD.owner_id
       OR NEW.node_id IS DISTINCT FROM OLD.node_id
       OR NEW.command_id IS DISTINCT FROM OLD.command_id
       OR NEW.kind IS DISTINCT FROM OLD.kind
       OR NEW.coalesce_key IS DISTINCT FROM OLD.coalesce_key
       OR NEW.preview_id IS DISTINCT FROM OLD.preview_id
       OR NEW.workspace_revision IS DISTINCT FROM OLD.workspace_revision
       OR NEW.source_run_id IS DISTINCT FROM OLD.source_run_id
       OR NEW.input_digest IS DISTINCT FROM OLD.input_digest
       OR NEW.cwd_ref IS DISTINCT FROM OLD.cwd_ref
       OR NEW.queued_at IS DISTINCT FROM OLD.queued_at
       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'harness operation identity is immutable';
    END IF;
    IF NEW.revision < OLD.revision OR NEW.attempts < OLD.attempts THEN
        RAISE EXCEPTION 'harness operation revision and attempts never decrease';
    END IF;
    IF OLD.state IN ('completed', 'failed') THEN
        RAISE EXCEPTION 'harness operation is final';
    END IF;
    IF OLD.state = 'unknown' AND NEW.state NOT IN ('unknown', 'completed', 'failed') THEN
        RAISE EXCEPTION 'unknown harness operation can only be settled by observation';
    END IF;
    IF OLD.state = 'queued' AND NEW.state NOT IN ('queued', 'running') THEN
        RAISE EXCEPTION 'queued harness operation must be claimed first';
    END IF;
    RETURN NEW;
END
$fn$;
CREATE TRIGGER harness_operations_guard BEFORE UPDATE ON harness_operations
    FOR EACH ROW EXECUTE FUNCTION swarmdeck_harness_operation_guard();
CREATE FUNCTION swarmdeck_harness_operation_nodelete() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    RAISE EXCEPTION 'harness operations and retirements are never deleted';
END
$fn$;
CREATE TRIGGER harness_operations_nodelete BEFORE DELETE ON harness_operations
    FOR EACH ROW EXECUTE FUNCTION swarmdeck_harness_operation_nodelete();

CREATE TABLE harness_revision_retirements (
    revision_ref text PRIMARY KEY REFERENCES harness_workspace_revisions (revision_ref) ON DELETE RESTRICT,
    owner_id     uuid NOT NULL,
    node_id      uuid NOT NULL,
    operation_id uuid NOT NULL REFERENCES harness_operations (operation_id) ON DELETE RESTRICT,
    retired_at   timestamptz NOT NULL DEFAULT now()
);
CREATE FUNCTION swarmdeck_harness_retirement_guard() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    RAISE EXCEPTION 'harness revision retirements are immutable';
END
$fn$;
CREATE TRIGGER harness_retirements_guard BEFORE UPDATE OR DELETE ON harness_revision_retirements
    FOR EACH ROW EXECUTE FUNCTION swarmdeck_harness_retirement_guard();

GRANT SELECT, INSERT, UPDATE ON harness_operations TO swarmdeck_runtime;
GRANT SELECT, INSERT ON harness_revision_retirements TO swarmdeck_runtime;
"""

DOWNGRADE_SQL = r"""
DROP TABLE IF EXISTS harness_revision_retirements CASCADE;
DROP TABLE IF EXISTS harness_operations CASCADE;
DROP FUNCTION IF EXISTS swarmdeck_harness_retirement_guard();
DROP FUNCTION IF EXISTS swarmdeck_harness_operation_nodelete();
DROP FUNCTION IF EXISTS swarmdeck_harness_operation_guard();
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    bind = op.get_bind()
    for table in ("harness_operations", "harness_revision_retirements"):
        if bind.exec_driver_sql(f"SELECT EXISTS (SELECT 1 FROM {table})").scalar():
            raise RuntimeError(f"{table} содержит строки: откат 0086 удалил бы историю операций и снятые ревизии")
    op.execute(DOWNGRADE_SQL)
