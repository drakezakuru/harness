"""core: управление, задачи, запуски, квитанции команд, внешние операции (DB-01/DB-02).

Значения CHECK — буквальные списки Wire v0.2; тест сверяет их с swarmdeck.wire.enums.
Новое значение перечисления = новая миграция, а не правка этой.
"""

from alembic import op
from swarmdeck.db import ddl

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

_HASH = "'^sha256:[0-9a-f]{64}$'"

_TABLES = [
    """
CREATE TABLE system_control (
    id             smallint PRIMARY KEY DEFAULT 1,
    paused         boolean NOT NULL DEFAULT false,
    pause_reason   text,
    stop_epoch     bigint NOT NULL DEFAULT 0,
    restore_epoch  bigint NOT NULL DEFAULT 0,
    restore_id     uuid,
    dispatch_ready boolean NOT NULL DEFAULT false,
    revision       bigint NOT NULL DEFAULT 1,
    updated_at     timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_system_control_singleton CHECK (id = 1),
    CONSTRAINT ck_system_control_epochs CHECK (stop_epoch >= 0 AND restore_epoch >= 0),
    CONSTRAINT ck_system_control_revision CHECK (revision >= 1)
)""",
    "INSERT INTO system_control (id) VALUES (1)",
    """
CREATE TABLE leader_leases (
    name         text PRIMARY KEY,
    holder_id    uuid NOT NULL,
    leader_epoch bigint NOT NULL,
    expires_at   timestamptz NOT NULL,
    revision     bigint NOT NULL DEFAULT 1,
    CONSTRAINT ck_leader_leases_epoch CHECK (leader_epoch >= 0),
    CONSTRAINT ck_leader_leases_revision CHECK (revision >= 1)
)""",
    """
CREATE TABLE tasks (
    id                 uuid PRIMARY KEY,
    parent_id          uuid REFERENCES tasks (id),
    root_id            uuid NOT NULL REFERENCES tasks (id),
    retry_of           uuid REFERENCES tasks (id),
    depth              integer NOT NULL DEFAULT 0,
    role               text NOT NULL,
    source             text NOT NULL,
    goal               text NOT NULL,
    params             jsonb NOT NULL DEFAULT '{}'::jsonb,
    important          boolean NOT NULL DEFAULT false,
    priority           integer NOT NULL DEFAULT 0,
    template_id        uuid,
    template_revision  bigint,
    input_artifact_ids uuid[] NOT NULL DEFAULT '{}',
    child_request_id   uuid,
    created_by         uuid NOT NULL,
    state              text NOT NULL,
    revision           bigint NOT NULL DEFAULT 1,
    resume_state       text,
    watchdog           text NOT NULL DEFAULT 'ok',
    active_run_id      uuid,
    run_epoch          bigint NOT NULL DEFAULT 0,
    wait_id            uuid,
    wait_generation    bigint NOT NULL DEFAULT 0,
    result_outcome     text,
    result             jsonb,
    artifact_ids       uuid[] NOT NULL DEFAULT '{}',
    queued_at          timestamptz NOT NULL DEFAULT now(),
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_tasks_depth CHECK (depth >= 0),
    CONSTRAINT ck_tasks_role CHECK (role IN
        ('researcher', 'finder', 'browser', 'coder', 'claim', 'verify')),
    CONSTRAINT ck_tasks_source CHECK (source IN ('owner', 'schedule', 'spawn', 'retry')),
    CONSTRAINT ck_tasks_state CHECK (state IN
        ('queued', 'starting', 'running', 'waiting', 'paused', 'done', 'failed', 'cancelled')),
    CONSTRAINT ck_tasks_revision CHECK (revision >= 1),
    CONSTRAINT ck_tasks_resume_state CHECK (resume_state IN ('queued', 'waiting')),
    CONSTRAINT ck_tasks_watchdog CHECK (watchdog IN ('ok', 'hung', 'unknown')),
    CONSTRAINT ck_tasks_epochs CHECK (run_epoch >= 0 AND wait_generation >= 0),
    CONSTRAINT ck_tasks_outcome CHECK (result_outcome IN
        ('completed', 'partial', 'failed', 'cancelled')),
    CONSTRAINT ck_tasks_tree CHECK (
        (parent_id IS NULL AND root_id = id AND depth = 0)
        OR (parent_id IS NOT NULL AND root_id <> id AND depth > 0)),
    CONSTRAINT ck_tasks_template CHECK ((template_id IS NULL) = (template_revision IS NULL)),
    CONSTRAINT ck_tasks_paused_resume CHECK ((state = 'paused') = (resume_state IS NOT NULL)),
    CONSTRAINT ck_tasks_terminal CHECK (
        (state IN ('done', 'failed', 'cancelled')) = (result_outcome IS NOT NULL)
        AND (state <> 'done' OR result_outcome IN ('completed', 'partial'))
        AND (state <> 'failed' OR result_outcome = 'failed')
        AND (state <> 'cancelled' OR result_outcome = 'cancelled')),
    CONSTRAINT ck_tasks_spawn_key CHECK (child_request_id IS NULL OR parent_id IS NOT NULL)
)""",
    "CREATE UNIQUE INDEX ux_tasks_spawn ON tasks (parent_id, child_request_id) "
    "WHERE child_request_id IS NOT NULL",
    "CREATE INDEX ix_tasks_queue ON tasks (priority DESC, queued_at, id) WHERE state = 'queued'",
    "CREATE INDEX ix_tasks_parent ON tasks (parent_id) WHERE parent_id IS NOT NULL",
    "CREATE INDEX ix_tasks_root ON tasks (root_id)",
    "CREATE INDEX ix_tasks_state ON tasks (state)",
    """
CREATE TABLE task_holds (
    hold_id    uuid PRIMARY KEY,
    task_id    uuid NOT NULL REFERENCES tasks (id),
    kind       text NOT NULL,
    reason     text NOT NULL,
    stop_epoch bigint,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_task_holds_kind CHECK (kind IN
        ('owner', 'system', 'restore', 'backup', 'subtree', 'preempt')),
    CONSTRAINT ck_task_holds_epoch CHECK (stop_epoch >= 0),
    CONSTRAINT ck_task_holds_system_epoch CHECK (kind <> 'system' OR stop_epoch IS NOT NULL)
)""",
    "CREATE INDEX ix_task_holds_task ON task_holds (task_id)",
    """
CREATE TABLE task_waits (
    wait_id                uuid PRIMARY KEY,
    task_id                uuid NOT NULL REFERENCES tasks (id),
    generation             bigint NOT NULL,
    reason                 text NOT NULL,
    question_id            uuid,
    question               text,
    choices                jsonb NOT NULL DEFAULT '[]'::jsonb,
    answer                 jsonb,
    completion_policy      text,
    operation_id           uuid,
    checkpoint_artifact_id uuid,
    satisfied              boolean NOT NULL DEFAULT false,
    created_at             timestamptz NOT NULL DEFAULT now(),
    satisfied_at           timestamptz,
    CONSTRAINT uq_task_waits_task_generation UNIQUE (task_id, generation),
    CONSTRAINT ck_task_waits_generation CHECK (generation >= 1),
    CONSTRAINT ck_task_waits_reason CHECK (reason IN
        ('owner', 'children', 'budget', 'resource', 'reconciliation')),
    CONSTRAINT ck_task_waits_policy CHECK (completion_policy IN ('all_terminal')),
    CONSTRAINT ck_task_waits_fields CHECK (
        (reason = 'owner') = (question_id IS NOT NULL)
        AND (reason = 'owner') = (question IS NOT NULL)
        AND (reason = 'children') = (completion_policy IS NOT NULL)
        AND (reason = 'reconciliation') = (operation_id IS NOT NULL)
        AND jsonb_typeof(choices) = 'array'
        AND (reason = 'owner' OR choices = '[]'::jsonb)
        AND (reason = 'owner' OR answer IS NULL)),
    CONSTRAINT ck_task_waits_satisfied CHECK (satisfied = (satisfied_at IS NOT NULL))
)""",
    """
CREATE TABLE task_wait_children (
    wait_id       uuid NOT NULL REFERENCES task_waits (wait_id),
    child_task_id uuid NOT NULL REFERENCES tasks (id),
    PRIMARY KEY (wait_id, child_task_id)
)""",
    """
CREATE FUNCTION enforce_task_hold_pause_invariant() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    target_task_id uuid;
    task_state text;
    has_holds boolean;
BEGIN
    IF TG_TABLE_NAME = 'tasks' THEN
        target_task_id := COALESCE(NEW.id, OLD.id);
    ELSE
        target_task_id := COALESCE(NEW.task_id, OLD.task_id);
    END IF;

    SELECT state INTO task_state FROM tasks WHERE id = target_task_id;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    SELECT EXISTS (SELECT 1 FROM task_holds WHERE task_id = target_task_id) INTO has_holds;
    IF (task_state = 'paused') IS DISTINCT FROM has_holds THEN
        RAISE EXCEPTION 'task holds must exist exactly while a task is paused'
            USING ERRCODE = '23514', CONSTRAINT = 'ck_task_holds_pause_invariant';
    END IF;
    RETURN NULL;
END;
$$""",
    """
CREATE CONSTRAINT TRIGGER ck_task_holds_pause_invariant
AFTER INSERT OR UPDATE OR DELETE ON task_holds
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
EXECUTE FUNCTION enforce_task_hold_pause_invariant()""",
    """
CREATE CONSTRAINT TRIGGER ck_tasks_holds_pause_invariant
AFTER INSERT OR UPDATE ON tasks
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
EXECUTE FUNCTION enforce_task_hold_pause_invariant()""",
    "ALTER TABLE tasks ADD CONSTRAINT fk_tasks_wait_id FOREIGN KEY (wait_id) "
    "REFERENCES task_waits (wait_id) DEFERRABLE INITIALLY DEFERRED",
    """
CREATE TABLE agent_runs (
    run_id            uuid PRIMARY KEY,
    task_id           uuid NOT NULL REFERENCES tasks (id),
    attempt_no        integer NOT NULL,
    lease_id          uuid NOT NULL,
    holder_id         uuid NOT NULL,
    status            text NOT NULL,
    lease_state       text NOT NULL,
    revision          bigint NOT NULL DEFAULT 1,
    run_epoch         bigint NOT NULL,
    leader_epoch      bigint NOT NULL,
    stop_epoch        bigint NOT NULL,
    restore_epoch     bigint NOT NULL,
    policy_revision   bigint NOT NULL,
    capabilities      text[] NOT NULL DEFAULT '{}',
    token_hash        text NOT NULL,
    issued_at         timestamptz NOT NULL DEFAULT now(),
    expires_at        timestamptz NOT NULL,
    last_heartbeat_at timestamptz,
    physical_ref      text,
    adapter           jsonb,
    prompt_bundle     jsonb,
    finished_at       timestamptz,
    CONSTRAINT uq_agent_runs_lease UNIQUE (lease_id),
    CONSTRAINT uq_agent_runs_task_attempt UNIQUE (task_id, attempt_no),
    CONSTRAINT uq_agent_runs_task_epoch UNIQUE (task_id, run_epoch),
    CONSTRAINT ck_agent_runs_attempt CHECK (attempt_no >= 1),
    CONSTRAINT ck_agent_runs_status CHECK (status IN
        ('starting', 'running', 'stopping', 'finished', 'failed', 'cancelled', 'lost')),
    CONSTRAINT ck_agent_runs_lease_state CHECK (lease_state IN ('active', 'revoked', 'expired')),
    CONSTRAINT ck_agent_runs_revision CHECK (revision >= 1),
    CONSTRAINT ck_agent_runs_epochs CHECK (
        run_epoch >= 1 AND leader_epoch >= 0 AND stop_epoch >= 0 AND restore_epoch >= 0),
    CONSTRAINT ck_agent_runs_policy CHECK (policy_revision >= 1),
    CONSTRAINT ck_agent_runs_token CHECK (token_hash ~ __HASH__)
)""".replace("__HASH__", _HASH),
    "CREATE UNIQUE INDEX ux_agent_runs_token ON agent_runs (token_hash)",
    "CREATE UNIQUE INDEX ux_agent_runs_active ON agent_runs (task_id) "
    "WHERE lease_state = 'active'",
    "ALTER TABLE tasks ADD CONSTRAINT fk_tasks_active_run_id FOREIGN KEY (active_run_id) "
    "REFERENCES agent_runs (run_id) DEFERRABLE INITIALLY DEFERRED",
    """
CREATE TABLE agent_checkpoints (
    run_id                  uuid NOT NULL REFERENCES agent_runs (run_id),
    step_seq                bigint NOT NULL,
    checkpoint_id           uuid NOT NULL,
    task_id                 uuid NOT NULL REFERENCES tasks (id),
    task_revision           bigint NOT NULL,
    prompt_bundle_id        uuid NOT NULL,
    adapter_digest          text NOT NULL,
    summary_artifact_id     uuid,
    message_artifact_ids    uuid[] NOT NULL DEFAULT '{}',
    completed_operation_ids uuid[] NOT NULL DEFAULT '{}',
    pending_operation_ids   uuid[] NOT NULL DEFAULT '{}',
    child_task_ids          uuid[] NOT NULL DEFAULT '{}',
    wait_id                 uuid,
    created_at              timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, step_seq),
    CONSTRAINT uq_agent_checkpoints_id UNIQUE (checkpoint_id),
    CONSTRAINT ck_agent_checkpoints_step CHECK (step_seq >= 0),
    CONSTRAINT ck_agent_checkpoints_digest CHECK (adapter_digest ~ __HASH__),
    CONSTRAINT ck_agent_checkpoints_disjoint CHECK (
        NOT (completed_operation_ids && pending_operation_ids))
)""".replace("__HASH__", _HASH),
    """
CREATE TABLE command_receipts (
    principal_id  uuid NOT NULL,
    command_kind  text NOT NULL,
    target_scope  text NOT NULL,
    command_id    uuid NOT NULL,
    request_hash  text NOT NULL,
    hash_version  text NOT NULL DEFAULT 'cmdhash-1',
    state         text NOT NULL,
    response      jsonb,
    entity_type   text,
    entity_id     uuid,
    operation_id  uuid,
    pinned        boolean NOT NULL DEFAULT false,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    expires_at    timestamptz,
    PRIMARY KEY (principal_id, command_kind, target_scope, command_id),
    CONSTRAINT ck_command_receipts_hash CHECK (request_hash ~ __HASH__),
    CONSTRAINT ck_command_receipts_version CHECK (hash_version = 'cmdhash-1'),
    CONSTRAINT ck_command_receipts_state CHECK (state IN ('accepted', 'completed', 'rejected'))
)""".replace("__HASH__", _HASH),
    "CREATE INDEX ix_command_receipts_expiry ON command_receipts (expires_at) "
    "WHERE expires_at IS NOT NULL AND NOT pinned",
    """
CREATE TABLE owner_command_registry (
    principal_id uuid NOT NULL,
    command_id   uuid NOT NULL,
    command_kind text NOT NULL,
    target_scope text NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (principal_id, command_id)
)""",
    """
CREATE TABLE external_operations (
    operation_id           uuid PRIMARY KEY,
    revision               bigint NOT NULL DEFAULT 1,
    task_id                uuid REFERENCES tasks (id),
    origin_run_id          uuid REFERENCES agent_runs (run_id),
    workflow_scope         text,
    approval_id            uuid,
    result_artifact_id     uuid,
    logical_action_key     text NOT NULL,
    kind                   text NOT NULL,
    safety                 text NOT NULL,
    arguments_hash         text NOT NULL,
    source_revision        bigint,
    state                  text NOT NULL,
    outcome_evidence_id    uuid,
    unknown_reason         text,
    remote_idempotency_key text,
    remote_ref             text,
    reconciliation_due_at  timestamptz,
    prepared_at            timestamptz NOT NULL DEFAULT now(),
    dispatched_at          timestamptz,
    settled_at             timestamptz,
    updated_at             timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_external_operations_revision CHECK (revision >= 1),
    CONSTRAINT ck_external_operations_kind CHECK (kind IN
        ('llm', 'search', 'fetch', 'browser_action', 'registration', 'credential_check',
         'model_verification', 'proxy', 'patch_accept', 'deployment', 'restore',
         'host_control')),
    CONSTRAINT ck_external_operations_safety CHECK (safety IN
        ('read_only', 'remote_idempotent', 'nonrepeatable')),
    CONSTRAINT ck_external_operations_state CHECK (state IN
        ('prepared', 'dispatched', 'succeeded', 'failed', 'unknown')),
    CONSTRAINT ck_external_operations_hash CHECK (arguments_hash ~ __HASH__),
    CONSTRAINT ck_external_operations_scope CHECK (task_id IS NOT NULL OR workflow_scope IS NOT NULL),
    CONSTRAINT ck_external_operations_unknown CHECK (state <> 'unknown' OR unknown_reason IS NOT NULL)
)""".replace("__HASH__", _HASH),
    "CREATE UNIQUE INDEX ux_external_operations_task_key "
    "ON external_operations (task_id, logical_action_key) WHERE task_id IS NOT NULL",
    "CREATE UNIQUE INDEX ux_external_operations_scope_key "
    "ON external_operations (workflow_scope, logical_action_key) WHERE task_id IS NULL",
    "CREATE INDEX ix_external_operations_unresolved ON external_operations "
    "(reconciliation_due_at) WHERE state IN ('dispatched', 'unknown')",
    """
CREATE TABLE operation_attempts (
    attempt_id           uuid PRIMARY KEY,
    operation_id         uuid NOT NULL REFERENCES external_operations (operation_id),
    attempt_no           integer NOT NULL,
    run_id               uuid REFERENCES agent_runs (run_id),
    state                text NOT NULL,
    outcome              text,
    sent                 text NOT NULL DEFAULT 'unknown',
    source_id            uuid,
    source_revision      bigint,
    price_revision       bigint,
    reservation_id       uuid,
    provider_request_ref text,
    request_hash         text,
    started_at           timestamptz NOT NULL DEFAULT now(),
    finished_at          timestamptz,
    accounting_revision  bigint NOT NULL DEFAULT 1,
    CONSTRAINT uq_operation_attempts_no UNIQUE (operation_id, attempt_no),
    CONSTRAINT ck_operation_attempts_no CHECK (attempt_no >= 1),
    CONSTRAINT ck_operation_attempts_state CHECK (state IN ('prepared', 'dispatched', 'final')),
    CONSTRAINT ck_operation_attempts_outcome CHECK (outcome IN
        ('success', 'error', 'cancelled', 'unknown')),
    CONSTRAINT ck_operation_attempts_sent CHECK (sent IN ('yes', 'no', 'unknown')),
    CONSTRAINT ck_operation_attempts_hash CHECK (request_hash ~ __HASH__),
    CONSTRAINT ck_operation_attempts_accounting CHECK (accounting_revision >= 1),
    CONSTRAINT ck_operation_attempts_final CHECK (
        (state = 'final') = (outcome IS NOT NULL AND finished_at IS NOT NULL))
)""".replace("__HASH__", _HASH),
]

_CRUD = (
    "system_control", "leader_leases", "tasks", "task_waits", "task_wait_children",
    "agent_runs", "command_receipts", "external_operations", "operation_attempts",
)


def upgrade() -> None:
    ddl.create_monotonic_function(op)
    for statement in _TABLES:
        op.execute(statement)

    ddl.monotonic(op, "system_control", "stop_epoch", "restore_epoch", "revision")
    ddl.monotonic(op, "leader_leases", "leader_epoch", "revision")
    ddl.monotonic(op, "tasks", "run_epoch", "wait_generation", "revision")
    ddl.monotonic(op, "agent_runs", "run_epoch", "leader_epoch", "stop_epoch", "revision")
    ddl.monotonic(op, "external_operations", "revision")
    ddl.append_only(op, "agent_checkpoints")

    for table in _CRUD:
        ddl.grant_runtime(op, table, "SELECT", "INSERT", "UPDATE")
    ddl.grant_runtime(op, "task_holds", "SELECT", "INSERT", "DELETE")
    ddl.grant_runtime(op, "agent_checkpoints", "SELECT", "INSERT")
    ddl.grant_runtime(op, "owner_command_registry", "SELECT", "INSERT")
    ddl.grant_retention(op, "command_receipts", "SELECT", "DELETE")
    ddl.grant_retention(op, "owner_command_registry", "SELECT", "DELETE")
