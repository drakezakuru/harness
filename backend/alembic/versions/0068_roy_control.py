"""МАСТЕР-РОЙ, волна 1: ядро `roy_control`.

Новые таблицы `roy_nodes`, `roy_job_specs`, `roy_agent_events`, `roy_node_metrics`,
`roy_audit_log`; проекция `roy_jobs` (SQL-view над `tasks` + `roy_job_specs`);
nullable `owner_id` как задел под мульти-тенантность; индексы и GRANT для runtime.
"""

from alembic import op

revision = "0068"
down_revision = "0067"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE IF NOT EXISTS roy_nodes (
    node_id         uuid PRIMARY KEY,
    name            text NOT NULL UNIQUE,
    host            text NOT NULL DEFAULT '',
    api_base        text NOT NULL DEFAULT '',
    roles           text[] NOT NULL DEFAULT '{}',
    max_agents      integer NOT NULL DEFAULT 1,
    enabled         boolean NOT NULL DEFAULT true,
    token_hash      text NOT NULL,
    token_issued_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at    timestamptz,
    health_failures integer NOT NULL DEFAULT 0,
    owner_id        uuid,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    revision        bigint NOT NULL DEFAULT 1,
    CONSTRAINT ck_roy_nodes_max_agents CHECK (max_agents >= 1),
    CONSTRAINT ck_roy_nodes_health CHECK (health_failures >= 0),
    CONSTRAINT ck_roy_nodes_revision CHECK (revision >= 1)
)
""")
    op.execute("CREATE INDEX IF NOT EXISTS ix_roy_nodes_enabled ON roy_nodes (enabled)")
    op.execute("GRANT SELECT, INSERT, UPDATE ON roy_nodes TO swarmdeck_runtime")

    op.execute("""
CREATE TABLE IF NOT EXISTS roy_job_specs (
    task_id            uuid PRIMARY KEY REFERENCES tasks (id) ON DELETE CASCADE,
    wave_id            uuid,
    title              text NOT NULL DEFAULT '',
    zone               text NOT NULL DEFAULT 'swarmdeck',
    role               text NOT NULL DEFAULT 'coder',
    model              text,
    bridge             text,
    budget_limit       numeric(12, 2),
    requires           jsonb NOT NULL DEFAULT '{}'::jsonb,
    node_pin           uuid REFERENCES roy_nodes (node_id),
    capabilities       text[] NOT NULL DEFAULT '{}',
    idempotency_key    text,
    lease_epoch        bigint NOT NULL DEFAULT 0,
    stop_epoch         bigint NOT NULL DEFAULT 0,
    retry_count        integer NOT NULL DEFAULT 0,
    owner_id           uuid,
    claimed_by_node_id uuid REFERENCES roy_nodes (node_id),
    claimed_at         timestamptz,
    started_at         timestamptz,
    finished_at        timestamptz,
    last_heartbeat_at  timestamptz,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_roy_specs_epochs CHECK (lease_epoch >= 0 AND stop_epoch >= 0),
    CONSTRAINT ck_roy_specs_retry CHECK (retry_count >= 0)
)
""")
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_roy_job_specs_idempotency "
        "ON roy_job_specs (idempotency_key) WHERE idempotency_key IS NOT NULL"
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_roy_job_specs_zone ON roy_job_specs (zone)")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_roy_job_specs_claimed_node "
        "ON roy_job_specs (claimed_by_node_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_roy_job_specs_wave ON roy_job_specs (wave_id) "
        "WHERE wave_id IS NOT NULL"
    )
    op.execute("GRANT SELECT, INSERT, UPDATE ON roy_job_specs TO swarmdeck_runtime")

    op.execute("""
CREATE TABLE IF NOT EXISTS roy_agent_events (
    event_id   bigserial PRIMARY KEY,
    job_id     uuid NOT NULL REFERENCES tasks (id) ON DELETE CASCADE,
    node_id    uuid NOT NULL REFERENCES roy_nodes (node_id),
    kind       text NOT NULL,
    payload    jsonb NOT NULL DEFAULT '{}'::jsonb,
    dedup_key  text,
    owner_id   uuid,
    at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_roy_agent_events_kind CHECK (kind IN ('step', 'tool', 'log', 'error', 'done'))
)
""")
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_roy_agent_events_dedup "
        "ON roy_agent_events (job_id, dedup_key) WHERE dedup_key IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_roy_agent_events_job "
        "ON roy_agent_events (job_id, event_id)"
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_roy_agent_events_at ON roy_agent_events (at)")
    op.execute("GRANT SELECT, INSERT ON roy_agent_events TO swarmdeck_runtime")
    op.execute("GRANT USAGE, SELECT ON SEQUENCE roy_agent_events_event_id_seq TO swarmdeck_runtime")

    op.execute("""
CREATE TABLE IF NOT EXISTS roy_node_metrics (
    metric_id       bigserial PRIMARY KEY,
    node_id         uuid NOT NULL REFERENCES roy_nodes (node_id) ON DELETE CASCADE,
    at              timestamptz NOT NULL DEFAULT now(),
    load1           real NOT NULL DEFAULT 0,
    load5           real NOT NULL DEFAULT 0,
    ram_free_mb     integer NOT NULL DEFAULT 0,
    ram_total_mb    integer NOT NULL DEFAULT 0,
    disk_free_gb    real NOT NULL DEFAULT 0,
    agents_running  integer NOT NULL DEFAULT 0,
    agents_max      integer NOT NULL DEFAULT 0,
    owner_id        uuid
)
""")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_roy_node_metrics_node_at "
        "ON roy_node_metrics (node_id, at DESC)"
    )
    op.execute("GRANT SELECT, INSERT ON roy_node_metrics TO swarmdeck_runtime")
    op.execute("GRANT USAGE, SELECT ON SEQUENCE roy_node_metrics_metric_id_seq TO swarmdeck_runtime")

    op.execute("""
CREATE TABLE IF NOT EXISTS roy_audit_log (
    seq        bigserial PRIMARY KEY,
    at         timestamptz NOT NULL DEFAULT now(),
    actor_kind text NOT NULL,
    actor_id   uuid,
    action     text NOT NULL,
    target     text NOT NULL DEFAULT '',
    payload    jsonb NOT NULL DEFAULT '{}'::jsonb,
    prev_hash  text NOT NULL,
    hash       text NOT NULL UNIQUE,
    owner_id   uuid,
    CONSTRAINT ck_roy_audit_actor CHECK (actor_kind IN ('owner', 'operator', 'node', 'system'))
)
""")
    op.execute("CREATE INDEX IF NOT EXISTS ix_roy_audit_log_at ON roy_audit_log (at)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_roy_audit_log_action ON roy_audit_log (action)")
    op.execute("GRANT SELECT, INSERT ON roy_audit_log TO swarmdeck_runtime")
    op.execute("GRANT USAGE, SELECT ON SEQUENCE roy_audit_log_seq_seq TO swarmdeck_runtime")

    op.execute("""
CREATE VIEW roy_jobs AS
SELECT t.id                    AS job_id,
       s.wave_id               AS wave_id,
       s.title                 AS title,
       t.goal                  AS prompt,
       s.zone                  AS zone,
       t.state                 AS state,
       COALESCE(s.claimed_by_node_id, s.node_pin) AS node_id,
       an.name                 AS agent_name,
       t.priority              AS priority,
       s.requires              AS requires,
       t.result                AS result,
       t.queued_at             AS queued_at,
       s.created_at            AS created_at,
       s.claimed_at            AS claimed_at,
       s.started_at            AS started_at,
       s.finished_at           AS finished_at,
       t.revision              AS revision,
       s.lease_epoch           AS lease_epoch,
       s.stop_epoch            AS stop_epoch,
       s.retry_count           AS retry_count,
       s.idempotency_key       AS idempotency_key,
       s.role                  AS role,
       s.model                 AS model,
       s.bridge                AS bridge,
       s.budget_limit          AS budget_limit,
       s.capabilities          AS capabilities,
       s.owner_id              AS owner_id
  FROM tasks t
  JOIN roy_job_specs s ON s.task_id = t.id
  LEFT JOIN agent_names an ON an.task_id = t.id
""")
    op.execute("GRANT SELECT ON roy_jobs TO swarmdeck_runtime")


def downgrade() -> None:
    op.execute("DROP VIEW IF EXISTS roy_jobs")
    op.execute("DROP TABLE IF EXISTS roy_audit_log")
    op.execute("DROP TABLE IF EXISTS roy_node_metrics")
    op.execute("DROP TABLE IF EXISTS roy_agent_events")
    op.execute("DROP TABLE IF EXISTS roy_job_specs")
    op.execute("DROP TABLE IF EXISTS roy_nodes")