"""0087: durable, immutable registry directives bound to one agent/task/run.

Only consumption time may transition NULL -> timestamp. Consumption does not
prove application. All rows are retained, including stale and consumed rows.
"""
from alembic import op

revision = "0087"
down_revision = "0086"
branch_labels = None
depends_on = None

UPGRADE_SQL = r"""
CREATE TABLE registry_directives (
    directive_id uuid PRIMARY KEY,
    owner_id uuid NOT NULL,
    command_id uuid NOT NULL,
    agent_id uuid NOT NULL REFERENCES agent_registry(agent_id) ON DELETE RESTRICT,
    task_id uuid NOT NULL REFERENCES tasks(id) ON DELETE RESTRICT,
    run_id uuid NOT NULL REFERENCES agent_runs(run_id) ON DELETE RESTRICT,
    run_epoch bigint NOT NULL CHECK (run_epoch > 0),
    text text NOT NULL CHECK (length(btrim(text)) > 0 AND length(text) <= 4000),
    created_at timestamptz NOT NULL DEFAULT now(),
    consumed_at timestamptz CHECK (consumed_at IS NULL OR consumed_at >= created_at),
    CONSTRAINT uq_registry_directives_command UNIQUE (owner_id, command_id),
    FOREIGN KEY (owner_id, command_id)
        REFERENCES owner_command_registry(principal_id, command_id) ON DELETE RESTRICT
);
CREATE INDEX ix_registry_directives_pending ON registry_directives(task_id, run_id, created_at)
    WHERE consumed_at IS NULL;
CREATE FUNCTION swarmdeck_registry_directive_guard() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'registry directive history cannot be deleted';
    END IF;
    IF (to_jsonb(NEW) - 'consumed_at') IS DISTINCT FROM (to_jsonb(OLD) - 'consumed_at')
       OR OLD.consumed_at IS NOT NULL OR NEW.consumed_at IS NULL THEN
        RAISE EXCEPTION 'registry directive identity is immutable; consume once';
    END IF;
    RETURN NEW;
END
$fn$;
CREATE TRIGGER registry_directives_guard BEFORE UPDATE OR DELETE ON registry_directives
    FOR EACH ROW EXECUTE FUNCTION swarmdeck_registry_directive_guard();
GRANT SELECT, INSERT, UPDATE ON registry_directives TO swarmdeck_runtime;
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    # Fence concurrent enqueue before inspecting emptiness; PostgreSQL holds
    # this lock until the caller's migration transaction commits or rolls back.
    op.get_bind().exec_driver_sql("LOCK TABLE registry_directives IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().exec_driver_sql("SELECT EXISTS (SELECT 1 FROM registry_directives)").scalar():
        raise RuntimeError("registry_directives contains history: downgrade refused")
    op.execute("DROP TABLE registry_directives")
    op.execute("DROP FUNCTION swarmdeck_registry_directive_guard()")
