"""C13: broker-сессии, scoped pages и квитанции операций."""

from alembic import op
from swarmdeck.db import ddl

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE browser_sessions (
    session_id uuid PRIMARY KEY,
    task_id uuid NOT NULL REFERENCES tasks(id),
    run_id uuid NOT NULL REFERENCES agent_runs(run_id),
    open_command_id uuid NOT NULL,
    open_arguments_hash text NOT NULL,
    lease_epoch bigint NOT NULL,
    revision bigint NOT NULL DEFAULT 1,
    state text NOT NULL,
    mode text NOT NULL,
    purpose text NOT NULL,
    resource_lease_id uuid REFERENCES resource_leases(resource_lease_id),
    policy_version text NOT NULL,
    expires_at timestamptz NOT NULL,
    renderer_handle text,
    handoff_ref uuid,
    owner_note text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz,
    CONSTRAINT ck_browser_sessions_state CHECK (state IN (
        'allocating', 'active_agent', 'handoff_pending', 'active_owner', 'resume_pending',
        'suspended', 'lost', 'closing', 'closed')),
    CONSTRAINT ck_browser_sessions_mode CHECK (mode IN ('observe', 'interact')),
    CONSTRAINT ck_browser_sessions_revision CHECK (revision >= 1),
    CONSTRAINT ck_browser_sessions_epoch CHECK (lease_epoch >= 0),
    CONSTRAINT ck_browser_sessions_open_hash CHECK (open_arguments_hash ~ '^sha256:[0-9a-f]{64}$')
)""")
    op.execute("""
CREATE UNIQUE INDEX uq_browser_sessions_live_run ON browser_sessions (run_id)
WHERE state NOT IN ('lost', 'closing', 'closed')""")
    op.execute(
        "CREATE UNIQUE INDEX uq_browser_sessions_run_open_command ON browser_sessions (run_id, open_command_id)"
    )
    op.execute("CREATE INDEX ix_browser_sessions_task ON browser_sessions (task_id, created_at)")
    op.execute("""
CREATE TABLE browser_pages (
    page_ref uuid PRIMARY KEY,
    session_id uuid NOT NULL REFERENCES browser_sessions(session_id) ON DELETE CASCADE,
    final_url text,
    renderer_page_handle text,
    opened_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz
)""")
    op.execute("CREATE INDEX ix_browser_pages_session ON browser_pages (session_id, opened_at)")
    op.execute("""
CREATE TABLE browser_operations (
    operation_id uuid PRIMARY KEY,
    session_id uuid NOT NULL REFERENCES browser_sessions(session_id) ON DELETE CASCADE,
    command_id uuid NOT NULL,
    kind text NOT NULL,
    arguments_hash text NOT NULL,
    state text NOT NULL DEFAULT 'prepared',
    result jsonb,
    session_revision_after bigint,
    external_operation_id uuid REFERENCES external_operations(operation_id),
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_browser_operations_session_command UNIQUE (session_id, command_id),
    CONSTRAINT ck_browser_operations_kind CHECK (kind IN ('navigate', 'click', 'type', 'extract', 'screenshot', 'download', 'close')),
    CONSTRAINT ck_browser_operations_state CHECK (state IN ('prepared', 'dispatched', 'succeeded', 'failed', 'unknown')),
    CONSTRAINT ck_browser_operations_revision CHECK (session_revision_after IS NULL OR session_revision_after >= 1),
    CONSTRAINT ck_browser_operations_hash CHECK (arguments_hash ~ '^sha256:[0-9a-f]{64}$')
)""")
    op.execute("CREATE INDEX ix_browser_operations_session_created ON browser_operations (session_id, created_at)")
    for table in ("browser_sessions", "browser_pages", "browser_operations"):
        ddl.grant_runtime(op, table, "SELECT", "INSERT", "UPDATE")
