"""DB-08: журнал сессий, точки возврата и идемпотентные receipts."""

from alembic import op
from swarmdeck.db import ddl
from swarmdeck.db.roles import RETENTION

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


_TABLES = [
    """
CREATE TABLE session_runs (
    session_id uuid PRIMARY KEY,
    task_id uuid NOT NULL REFERENCES tasks(id) ON DELETE RESTRICT,
    root_task_id uuid NOT NULL REFERENCES tasks(id) ON DELETE RESTRICT,
    run_id uuid NOT NULL UNIQUE REFERENCES agent_runs(run_id) ON DELETE RESTRICT,
    run_epoch bigint NOT NULL,
    parent_session_id uuid REFERENCES session_runs(session_id) ON DELETE RESTRICT,
    role text NOT NULL,
    subrole text,
    adapter jsonb NOT NULL DEFAULT '{}'::jsonb,
    prompt_bundle_id uuid,
    prompt_bundle_revision bigint,
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    outcome text,
    entry_count bigint NOT NULL DEFAULT 0,
    first_seq bigint,
    last_seq bigint NOT NULL DEFAULT 0,
    entries_truncated boolean NOT NULL DEFAULT false,
    transcript_artifact_id uuid,
    last_rollback_point_id uuid,
    retention_class text NOT NULL DEFAULT 'pinned',
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_session_runs_counters CHECK
        (run_epoch >= 1 AND entry_count >= 0 AND last_seq >= 0),
    CONSTRAINT ck_session_runs_entry_bounds CHECK
        ((entry_count = 0 AND first_seq IS NULL AND last_seq = 0) OR
         (entry_count > 0 AND first_seq >= 1 AND last_seq = entry_count)),
    CONSTRAINT ck_session_runs_finished_outcome CHECK
        ((finished_at IS NULL) = (outcome IS NULL)),
    CONSTRAINT ck_session_runs_outcome CHECK
        (outcome IN ('completed', 'partial', 'failed', 'cancelled')),
    CONSTRAINT ck_session_runs_retention_class CHECK
        (retention_class IN ('standard', 'pinned')),
    CONSTRAINT ck_session_runs_parent CHECK
        (parent_session_id IS NULL OR parent_session_id <> session_id)
)""",
    "CREATE INDEX ix_session_runs_task ON session_runs (root_task_id, task_id)",
    "CREATE INDEX ix_session_runs_parent ON session_runs (parent_session_id)",
    "CREATE INDEX ix_session_runs_active ON session_runs (started_at) WHERE finished_at IS NULL",
    """
CREATE TABLE journal_entries (
    entry_id uuid PRIMARY KEY,
    session_id uuid NOT NULL REFERENCES session_runs(session_id) ON DELETE RESTRICT,
    seq bigint NOT NULL,
    kind text NOT NULL,
    occurred_at timestamptz NOT NULL DEFAULT now(),
    actor_run_id uuid REFERENCES agent_runs(run_id) ON DELETE RESTRICT,
    operation_id uuid REFERENCES external_operations(operation_id) ON DELETE RESTRICT,
    attempt_id uuid REFERENCES operation_attempts(attempt_id) ON DELETE RESTRICT,
    summary text NOT NULL,
    payload_artifact_id uuid,
    payload_digest text,
    payload_bytes bigint,
    payload_truncated boolean NOT NULL DEFAULT false,
    classification text NOT NULL DEFAULT 'model_safe',
    redaction_state text NOT NULL DEFAULT 'none',
    correlation_id uuid NOT NULL,
    CONSTRAINT uq_journal_entries_session_seq UNIQUE (session_id, seq),
    CONSTRAINT ck_journal_entries_seq CHECK (seq >= 1),
    CONSTRAINT ck_journal_entries_kind CHECK (kind ~ '^[a-z][a-z0-9_]{0,63}$'),
    CONSTRAINT ck_journal_entries_redaction_state CHECK
        (redaction_state IN ('none', 'partial', 'full')),
    CONSTRAINT ck_journal_entries_payload_metadata CHECK
        ((payload_artifact_id IS NULL AND payload_digest IS NULL AND payload_bytes IS NULL
          AND payload_truncated = false) OR
         (payload_artifact_id IS NOT NULL AND payload_digest IS NOT NULL
          AND payload_bytes IS NOT NULL AND payload_bytes >= 0))
)""",
    "CREATE INDEX ix_journal_entries_occurred ON journal_entries (session_id, occurred_at, seq)",
    """
CREATE TABLE rollback_points (
    rollback_point_id uuid PRIMARY KEY,
    revision bigint NOT NULL DEFAULT 1,
    scope text NOT NULL,
    reason text NOT NULL,
    trigger text NOT NULL,
    trigger_operation_id uuid REFERENCES external_operations(operation_id) ON DELETE RESTRICT,
    task_id uuid REFERENCES tasks(id) ON DELETE RESTRICT,
    run_id uuid REFERENCES agent_runs(run_id) ON DELETE RESTRICT,
    release_id uuid,
    consistency_epoch bigint NOT NULL,
    target_revision bigint NOT NULL,
    state text NOT NULL,
    domains text[] NOT NULL,
    manifest jsonb NOT NULL DEFAULT '{}'::jsonb,
    manifest_artifact_id uuid,
    db_watermark bigint,
    file_snapshot_ref text,
    bytes bigint NOT NULL DEFAULT 0,
    inodes bigint NOT NULL DEFAULT 0,
    expires_at timestamptz,
    captured_at timestamptz NOT NULL DEFAULT now(),
    consumed_by_revert_id uuid,
    CONSTRAINT ck_rollback_points_counters CHECK
        (revision >= 1 AND consistency_epoch >= 0 AND target_revision >= 0),
    CONSTRAINT ck_rollback_points_capacity CHECK (bytes >= 0 AND inodes >= 0),
    CONSTRAINT ck_rollback_points_scope CHECK (scope IN ('task', 'run', 'release', 'system')),
    CONSTRAINT ck_rollback_points_state CHECK (state IN ('capturing', 'ready', 'invalid')),
    CONSTRAINT ck_rollback_points_task_scope CHECK
        (scope NOT IN ('task', 'run') OR task_id IS NOT NULL),
    CONSTRAINT ck_rollback_points_run_scope CHECK (scope <> 'run' OR run_id IS NOT NULL),
    CONSTRAINT ck_rollback_points_release_scope CHECK (scope <> 'release' OR release_id IS NOT NULL)
)""",
    "CREATE INDEX ix_rollback_points_task ON rollback_points (task_id, captured_at)",
    "CREATE INDEX ix_rollback_points_run ON rollback_points (run_id, captured_at)",
    """
CREATE TABLE revert_receipts (
    revert_id uuid PRIMARY KEY,
    rollback_point_id uuid NOT NULL REFERENCES rollback_points(rollback_point_id) ON DELETE RESTRICT,
    expected_revision bigint NOT NULL,
    mode text NOT NULL DEFAULT 'safe',
    state text NOT NULL,
    reverted_domains text[] NOT NULL DEFAULT '{}',
    skipped_domains jsonb NOT NULL DEFAULT '[]'::jsonb,
    unreverted_effect_ids uuid[] NOT NULL DEFAULT '{}',
    new_epoch bigint,
    resumed_state text NOT NULL DEFAULT 'paused',
    operation_id uuid,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_revert_receipts_state CHECK
        (state IN ('prepared', 'applying', 'reverted', 'partial', 'failed', 'unknown')),
    CONSTRAINT ck_revert_receipts_mode CHECK (mode IN ('safe', 'full')),
    CONSTRAINT ck_revert_receipts_expected_revision CHECK (expected_revision >= 0)
)""",
    "CREATE INDEX ix_revert_receipts_point ON revert_receipts (rollback_point_id, created_at)",
]


_RETENTION_BLOCKED = """
CREATE FUNCTION swarmdeck_session_retention_blocked(target_session_id uuid)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public AS $fn$
    SELECT EXISTS (
        SELECT 1
        FROM public.session_runs s
        LEFT JOIN public.tasks t ON t.id = s.task_id
        LEFT JOIN public.agent_runs r ON r.run_id = s.run_id
        WHERE s.session_id = target_session_id
          AND (s.finished_at IS NULL
               OR t.id IS NULL OR t.state NOT IN ('done', 'failed', 'cancelled')
               OR (r.run_id IS NOT NULL AND r.status NOT IN ('finished', 'failed', 'cancelled')))
    ) OR EXISTS (
        SELECT 1
        FROM public.session_runs s
        JOIN public.session_runs child ON child.parent_session_id = s.session_id
        WHERE s.session_id = target_session_id AND child.finished_at IS NULL
    ) OR EXISTS (
        SELECT 1
        FROM public.session_runs s
        JOIN public.external_operations o ON o.task_id = s.task_id OR o.origin_run_id = s.run_id
        WHERE s.session_id = target_session_id
          AND o.state IN ('prepared', 'dispatched', 'unknown')
    ) OR EXISTS (
        SELECT 1
        FROM public.session_runs s
        JOIN public.rollback_points p ON p.task_id = s.task_id OR p.run_id = s.run_id
        WHERE s.session_id = target_session_id AND p.state IN ('capturing', 'ready')
    )
$fn$;
"""


def upgrade() -> None:
    for statement in _TABLES:
        op.execute(statement)

    ddl.append_only(op, "journal_entries")

    op.execute("ALTER TABLE session_runs ENABLE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY session_runs_runtime_select ON session_runs "
        "FOR SELECT TO swarmdeck_runtime USING (true)"
    )
    op.execute(
        "CREATE POLICY session_runs_runtime_insert ON session_runs "
        "FOR INSERT TO swarmdeck_runtime WITH CHECK (true)"
    )
    op.execute(
        "CREATE POLICY session_runs_runtime_update ON session_runs "
        "FOR UPDATE TO swarmdeck_runtime USING (true) WITH CHECK (true)"
    )
    op.execute(
        "CREATE POLICY session_runs_retention_select ON session_runs "
        "FOR SELECT TO swarmdeck_retention USING (true)"
    )
    op.execute(_RETENTION_BLOCKED)
    op.execute(
        "CREATE POLICY session_runs_retention_delete ON session_runs "
        "FOR DELETE TO swarmdeck_retention USING "
        "(retention_class = 'standard' AND "
        "NOT public.swarmdeck_session_retention_blocked(session_id))"
    )
    op.execute("REVOKE ALL ON FUNCTION swarmdeck_session_retention_blocked(uuid) FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION swarmdeck_session_retention_blocked(uuid) TO {RETENTION}")

    ddl.grant_runtime(op, "session_runs", "SELECT", "INSERT", "UPDATE")
    ddl.grant_runtime(op, "journal_entries", "SELECT", "INSERT")
    ddl.grant_runtime(op, "rollback_points", "SELECT", "INSERT", "UPDATE")
    ddl.grant_runtime(op, "revert_receipts", "SELECT", "INSERT", "UPDATE")
    ddl.grant_retention(op, "session_runs", "SELECT", "DELETE")
