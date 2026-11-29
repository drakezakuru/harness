"""МАСТЕР-РОЙ: интеграция волн — node_id в реестре, SSH-поля узла, флаги и настройки.

Идемпотентно: ADD COLUMN IF NOT EXISTS, CREATE TABLE IF NOT EXISTS, DROP CONSTRAINT IF EXISTS.
Перед сменой типа roy_job_specs.budget_limit снимаем и пересоздаём view roy_jobs:
PostgreSQL запрещает ALTER COLUMN TYPE для колонки, на которую опирается view.
Тело view повторяет 0068_roy_control.py без изменений.
"""

from alembic import op

revision = "0069"
down_revision = "0068"
branch_labels = None
depends_on = None


UPGRADE_SQL = """
-- Волна 0: узел в реестре агентов. Выбрано text (версия владельца зоны agent_registry),
-- а не uuid из волны 6: roy launch знает имя узла (chi1), а не uuid.
ALTER TABLE agent_registry ADD COLUMN IF NOT EXISTS node_id text;
CREATE INDEX IF NOT EXISTS ix_agent_registry_node ON agent_registry (node_id, status);

-- Волна 2: SSH-поля узла и подтверждение owner.
ALTER TABLE roy_nodes
    ADD COLUMN IF NOT EXISTS ssh_port integer NOT NULL DEFAULT 22,
    ADD COLUMN IF NOT EXISTS ssh_user text NOT NULL DEFAULT 'root',
    ADD COLUMN IF NOT EXISTS ssh_key_ciphertext bytea,
    ADD COLUMN IF NOT EXISTS ssh_key_nonce bytea,
    ADD COLUMN IF NOT EXISTS ssh_key_version integer,
    ADD COLUMN IF NOT EXISTS ssh_key_crypto_version text,
    ADD COLUMN IF NOT EXISTS ssh_key_mask text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS ssh_fingerprint text,
    ADD COLUMN IF NOT EXISTS node_token_ciphertext bytea,
    ADD COLUMN IF NOT EXISTS node_token_nonce bytea,
    ADD COLUMN IF NOT EXISTS node_token_version integer,
    ADD COLUMN IF NOT EXISTS node_token_crypto_version text,
    ADD COLUMN IF NOT EXISTS approval_state text NOT NULL DEFAULT 'active',
    ADD COLUMN IF NOT EXISTS added_by uuid,
    ADD COLUMN IF NOT EXISTS approved_by uuid,
    ADD COLUMN IF NOT EXISTS approved_at timestamptz;

-- Волна 2: 0 = «авто по RAM/CPU»; ограничение волны 1 (>= 1) расширяем до >= 0.
ALTER TABLE roy_nodes DROP CONSTRAINT IF EXISTS ck_roy_nodes_max_agents;
ALTER TABLE roy_nodes ADD CONSTRAINT ck_roy_nodes_max_agents CHECK (max_agents >= 0);
CREATE INDEX IF NOT EXISTS ix_roy_nodes_approval ON roy_nodes (approval_state);
GRANT SELECT, INSERT, UPDATE, DELETE ON roy_nodes TO swarmdeck_runtime;

-- Волна 3: флаги экранов, настройки, пауза агента, маркер read-only.
CREATE TABLE IF NOT EXISTS roy_feature_flags (
    screen      text PRIMARY KEY,
    enabled     boolean NOT NULL DEFAULT true,
    revision    bigint NOT NULL DEFAULT 1,
    updated_by  uuid,
    updated_at  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_roy_feature_flags_screen CHECK (screen IN ('monitor','queue','settings','audit')),
    CONSTRAINT ck_roy_feature_flags_revision CHECK (revision >= 1)
);
INSERT INTO roy_feature_flags (screen, enabled, revision) VALUES
    ('monitor', true, 1), ('queue', true, 1), ('settings', true, 1), ('audit', true, 1)
ON CONFLICT (screen) DO NOTHING;
GRANT SELECT, INSERT, UPDATE ON roy_feature_flags TO swarmdeck_runtime;

CREATE TABLE IF NOT EXISTS roy_settings (
    singleton_id          smallint PRIMARY KEY DEFAULT 1,
    revision              bigint NOT NULL DEFAULT 1,
    budget_limit_usd      numeric(12,2) NOT NULL DEFAULT 50,
    budget_window_hours   integer NOT NULL DEFAULT 24,
    max_agents            integer,
    max_agents_hard_cap   integer NOT NULL DEFAULT 3,
    ram_min_free_mb       integer NOT NULL DEFAULT 2048,
    cpu_max_load1         real NOT NULL DEFAULT 3.0,
    disk_min_free_gb      real NOT NULL DEFAULT 20,
    models                jsonb NOT NULL DEFAULT
        '["ds/deepseek-v4.1-flash-1017","kimi-k3","flash","pro"]'::jsonb,
    storage_hot_days      integer NOT NULL DEFAULT 30,
    archive_enabled       boolean NOT NULL DEFAULT true,
    home_retention_days   integer NOT NULL DEFAULT 7,
    log_max_mb            integer NOT NULL DEFAULT 100,
    log_files             integer NOT NULL DEFAULT 3,
    telemetry_enabled     boolean NOT NULL DEFAULT false,
    telemetry_endpoint    text,
    role_permissions      jsonb NOT NULL DEFAULT
        '{"owner":["*"],"operator":["pause","stop","restart","jobs","nodes","settings","keys"]}'::jsonb,
    owner_id              uuid,
    updated_by            uuid,
    updated_at            timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_roy_settings_singleton CHECK (singleton_id = 1),
    CONSTRAINT ck_roy_settings_revision CHECK (revision >= 1),
    CONSTRAINT ck_roy_settings_budget CHECK (budget_limit_usd >= 0)
);
INSERT INTO roy_settings (singleton_id) VALUES (1) ON CONFLICT DO NOTHING;
GRANT SELECT, INSERT, UPDATE ON roy_settings TO swarmdeck_runtime;

CREATE TABLE IF NOT EXISTS roy_agent_controls (
    agent_id   uuid PRIMARY KEY REFERENCES agent_registry(agent_id) ON DELETE CASCADE,
    paused     boolean NOT NULL DEFAULT false,
    updated_by uuid,
    updated_at timestamptz NOT NULL DEFAULT now()
);
GRANT SELECT, INSERT, UPDATE, DELETE ON roy_agent_controls TO swarmdeck_runtime;

CREATE TABLE IF NOT EXISTS roy_control_state (
    singleton_id smallint PRIMARY KEY DEFAULT 1,
    read_only    boolean NOT NULL DEFAULT false,
    reason       text,
    revision     bigint NOT NULL DEFAULT 1,
    changed_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_roy_control_state_singleton CHECK (singleton_id = 1)
);
INSERT INTO roy_control_state (singleton_id, read_only) VALUES (1, false)
ON CONFLICT (singleton_id) DO NOTHING;
GRANT SELECT, INSERT, UPDATE ON roy_control_state TO swarmdeck_runtime;

-- Волна 3: хеш-цепочка существующего audit_log.
ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS hash text;
ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS prev_hash text;
CREATE INDEX IF NOT EXISTS ix_audit_log_chain ON audit_log (occurred_at DESC, audit_id DESC);

-- Волна 5: дневной лимит и журнал расхода.
CREATE TABLE IF NOT EXISTS roy_economy_settings (
    owner_id uuid PRIMARY KEY,
    daily_limit_usd numeric(24,12) NOT NULL DEFAULT 50 CHECK (daily_limit_usd > 0),
    window_hours integer NOT NULL DEFAULT 24 CHECK (window_hours BETWEEN 1 AND 168),
    revision bigint NOT NULL DEFAULT 1,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
GRANT SELECT, INSERT, UPDATE ON roy_economy_settings TO swarmdeck_runtime;

CREATE TABLE IF NOT EXISTS roy_usage_ledger (
    ledger_id uuid PRIMARY KEY,
    owner_id uuid,
    job_id uuid,
    wave_id uuid,
    source text NOT NULL,
    event_key text NOT NULL,
    model text,
    agent text,
    tokens_in bigint NOT NULL DEFAULT 0,
    tokens_out bigint NOT NULL DEFAULT 0,
    cache_read bigint NOT NULL DEFAULT 0,
    cost_usd numeric(24,12),
    observed_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (source, event_key)
);
CREATE INDEX IF NOT EXISTS ix_roy_usage_ledger_job ON roy_usage_ledger (job_id, observed_at);
CREATE INDEX IF NOT EXISTS ix_roy_usage_ledger_owner ON roy_usage_ledger (owner_id, observed_at);
CREATE INDEX IF NOT EXISTS ix_roy_usage_ledger_wave ON roy_usage_ledger (wave_id);
GRANT SELECT, INSERT ON roy_usage_ledger TO swarmdeck_runtime;

-- Лимит задачи волны 5 хочет большую точность, чем numeric(12,2) волны 1.
-- PostgreSQL не даёт менять тип колонки, на которую опирается view roy_jobs
-- (правило _RETURN), поэтому проекцию временно снимаем и создаём заново.
DROP VIEW IF EXISTS roy_jobs;
ALTER TABLE roy_job_specs ALTER COLUMN budget_limit TYPE numeric(24,12);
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
  LEFT JOIN agent_names an ON an.task_id = t.id;

-- Волна 6: opt-in телеметрия и очередь отправки.
CREATE TABLE IF NOT EXISTS roy_telemetry_settings (
    singleton_id   smallint PRIMARY KEY,
    owner_id       uuid,
    enabled        boolean NOT NULL DEFAULT false,
    consent_version text,
    consented_at   timestamptz,
    endpoint       text,
    revision       bigint NOT NULL DEFAULT 1,
    updated_at     timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_roy_telemetry_singleton CHECK (singleton_id = 1),
    CONSTRAINT ck_roy_telemetry_revision CHECK (revision >= 1)
);
GRANT SELECT, INSERT, UPDATE ON roy_telemetry_settings TO swarmdeck_runtime;

CREATE TABLE IF NOT EXISTS roy_telemetry_spool (
    id              bigserial PRIMARY KEY,
    owner_id        uuid,
    at              timestamptz NOT NULL DEFAULT now(),
    kind            text NOT NULL,
    payload         jsonb NOT NULL,
    attempts        integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    sent_at         timestamptz,
    last_error      text,
    CONSTRAINT ck_roy_telemetry_kind CHECK (kind IN ('error', 'metric', 'task', 'node')),
    CONSTRAINT ck_roy_telemetry_attempts CHECK (attempts >= 0)
);
CREATE INDEX IF NOT EXISTS ix_roy_telemetry_spool_due
    ON roy_telemetry_spool (next_attempt_at) WHERE sent_at IS NULL;
GRANT SELECT, INSERT, UPDATE, DELETE ON roy_telemetry_spool TO swarmdeck_runtime;
GRANT USAGE, SELECT ON SEQUENCE roy_telemetry_spool_id_seq TO swarmdeck_runtime;

-- Волна 6: архиву нужен DELETE горячих событий; карте — только чтение.
GRANT SELECT, INSERT, DELETE ON roy_agent_events TO swarmdeck_runtime;
GRANT SELECT ON roy_nodes, roy_node_metrics, roy_job_specs, roy_jobs TO swarmdeck_runtime;
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS roy_telemetry_spool")
    op.execute("DROP TABLE IF EXISTS roy_telemetry_settings")
    op.execute("DROP TABLE IF EXISTS roy_usage_ledger")
    op.execute("DROP TABLE IF EXISTS roy_economy_settings")
    op.execute("DROP TABLE IF EXISTS roy_agent_controls")
    op.execute("DROP TABLE IF EXISTS roy_settings")
    op.execute("DROP TABLE IF EXISTS roy_feature_flags")
    op.execute("ALTER TABLE roy_nodes DROP CONSTRAINT IF EXISTS ck_roy_nodes_max_agents")
    op.execute("ALTER TABLE roy_nodes ADD CONSTRAINT ck_roy_nodes_max_agents CHECK (max_agents >= 1)")
    op.execute("DROP INDEX IF EXISTS ix_roy_nodes_approval")
    op.execute("ALTER TABLE roy_nodes DROP COLUMN IF EXISTS approved_at")
    op.execute("ALTER TABLE roy_nodes DROP COLUMN IF EXISTS approved_by")
    op.execute("ALTER TABLE roy_nodes DROP COLUMN IF EXISTS added_by")
    op.execute("ALTER TABLE roy_nodes DROP COLUMN IF EXISTS approval_state")
    op.execute("ALTER TABLE roy_nodes DROP COLUMN IF EXISTS node_token_crypto_version")
    op.execute("ALTER TABLE roy_nodes DROP COLUMN IF EXISTS node_token_version")
    op.execute("ALTER TABLE roy_nodes DROP COLUMN IF EXISTS node_token_nonce")
    op.execute("ALTER TABLE roy_nodes DROP COLUMN IF EXISTS node_token_ciphertext")
    op.execute("ALTER TABLE roy_nodes DROP COLUMN IF EXISTS ssh_fingerprint")
    op.execute("ALTER TABLE roy_nodes DROP COLUMN IF EXISTS ssh_key_mask")
    op.execute("ALTER TABLE roy_nodes DROP COLUMN IF EXISTS ssh_key_crypto_version")
    op.execute("ALTER TABLE roy_nodes DROP COLUMN IF EXISTS ssh_key_version")
    op.execute("ALTER TABLE roy_nodes DROP COLUMN IF EXISTS ssh_key_nonce")
    op.execute("ALTER TABLE roy_nodes DROP COLUMN IF EXISTS ssh_key_ciphertext")
    op.execute("ALTER TABLE roy_nodes DROP COLUMN IF EXISTS ssh_user")
    op.execute("ALTER TABLE roy_nodes DROP COLUMN IF EXISTS ssh_port")
    op.execute("DROP INDEX IF EXISTS ix_agent_registry_node")
    op.execute("ALTER TABLE agent_registry DROP COLUMN IF EXISTS node_id")