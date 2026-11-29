"""DB-03: budget reservations and append-only usage ledger (C06/C07)."""

from alembic import op
from swarmdeck.db import ddl

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


_TABLES = [
    """
CREATE TABLE budget_policies (
    scope text PRIMARY KEY,
    revision bigint NOT NULL DEFAULT 1,
    currency text NOT NULL DEFAULT 'USD',
    "limit" numeric(24,12),
    window_seconds bigint NOT NULL,
    enabled boolean NOT NULL,
    configured boolean NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_budget_policies_scope CHECK (scope IN ('paid_global', 'consumables')),
    CONSTRAINT ck_budget_policies_revision CHECK (revision >= 1),
    CONSTRAINT ck_budget_policies_currency CHECK (currency = 'USD'),
    CONSTRAINT ck_budget_policies_window CHECK (window_seconds >= 1),
    CONSTRAINT ck_budget_policies_limit CHECK ("limit" IS NULL OR "limit" >= 0),
    CONSTRAINT ck_budget_policies_configured CHECK
        ((configured AND "limit" IS NOT NULL) OR (NOT configured AND "limit" IS NULL))
)""",
    """
CREATE TABLE budget_locks (
    scope text PRIMARY KEY REFERENCES budget_policies (scope),
    blocked boolean NOT NULL DEFAULT false,
    anomaly_event_id uuid,
    updated_at timestamptz NOT NULL DEFAULT now()
)""",
    """
CREATE TABLE budget_reservations (
    reservation_id uuid PRIMARY KEY,
    revision bigint NOT NULL DEFAULT 1,
    attempt_id uuid NOT NULL UNIQUE REFERENCES operation_attempts (attempt_id),
    upper_bound_usd numeric(24,12) NOT NULL,
    source_revision bigint NOT NULL,
    price_revision bigint NOT NULL,
    state text NOT NULL DEFAULT 'held',
    actual_cost_usd numeric(24,12),
    settlement_event_id uuid,
    created_at timestamptz NOT NULL DEFAULT now(),
    dispatched_at timestamptz,
    settled_at timestamptz,
    CONSTRAINT ck_budget_reservations_revision CHECK (revision >= 1),
    CONSTRAINT ck_budget_reservations_bound CHECK (upper_bound_usd >= 0),
    CONSTRAINT ck_budget_reservations_revisions CHECK
        (source_revision >= 0 AND price_revision >= 0),
    CONSTRAINT ck_budget_reservations_actual CHECK
        (actual_cost_usd IS NULL OR actual_cost_usd >= 0),
    CONSTRAINT ck_budget_reservations_state CHECK
        (state IN ('held', 'dispatched', 'uncertain', 'settled', 'released')),
    CONSTRAINT ck_budget_reservations_settled CHECK
        (state <> 'settled' OR actual_cost_usd IS NOT NULL),
    CONSTRAINT ck_budget_reservations_released CHECK
        (state <> 'released' OR actual_cost_usd IS NULL),
    CONSTRAINT ck_budget_reservations_dispatch_time CHECK
        (state NOT IN ('dispatched', 'uncertain', 'settled') OR dispatched_at IS NOT NULL)
)""",
    """
CREATE TABLE reservation_scopes (
    reservation_id uuid NOT NULL REFERENCES budget_reservations (reservation_id),
    scope text NOT NULL REFERENCES budget_policies (scope),
    policy_revision bigint NOT NULL,
    CONSTRAINT pk_reservation_scopes PRIMARY KEY (reservation_id, scope),
    CONSTRAINT ck_reservation_scopes_revision CHECK (policy_revision >= 1),
    CONSTRAINT ck_reservation_scopes_scope CHECK (scope IN ('paid_global', 'consumables'))
)""",
    """
CREATE TABLE usage_events (
    event_id uuid PRIMARY KEY,
    event_key text NOT NULL UNIQUE,
    schema_version text NOT NULL DEFAULT '0.2',
    entry_kind text NOT NULL,
    accounting_revision bigint NOT NULL,
    correction_of uuid,
    attempt_id uuid REFERENCES operation_attempts (attempt_id),
    operation_id uuid REFERENCES external_operations (operation_id),
    task_id uuid REFERENCES tasks (id),
    run_id uuid REFERENCES agent_runs (run_id),
    credential_id uuid,
    source_id uuid,
    service text NOT NULL,
    account_ref text,
    model text,
    agent_role text,
    purpose text NOT NULL,
    kind text NOT NULL,
    paid boolean,
    outcome text,
    sent text NOT NULL,
    tokens_in bigint,
    tokens_out bigint,
    cache_read_tokens bigint,
    cache_write_tokens bigint,
    credits_amount numeric(24,12),
    credits_unit text,
    cost_usd numeric(24,12),
    cost_basis text NOT NULL,
    occurred_at timestamptz NOT NULL,
    incurred_at timestamptz,
    observed_at timestamptz NOT NULL DEFAULT now(),
    source_revision bigint,
    price_revision bigint,
    meta jsonb NOT NULL DEFAULT '{}'::jsonb,
    CONSTRAINT ck_usage_events_schema CHECK (schema_version = '0.2'),
    CONSTRAINT ck_usage_events_entry_kind CHECK
        (entry_kind IN ('attempt_final', 'adjustment', 'balance_snapshot')),
    CONSTRAINT ck_usage_events_revision CHECK (accounting_revision >= 1),
    CONSTRAINT ck_usage_events_purpose CHECK
        (purpose IN ('task', 'credential_check', 'verify', 'claim', 'reconciliation', 'system')),
    CONSTRAINT ck_usage_events_kind CHECK
        (kind IN ('llm_request', 'registration', 'captcha_solve', 'balance_snapshot', 'other')),
    CONSTRAINT ck_usage_events_outcome CHECK
        (outcome IS NULL OR outcome IN ('success', 'error', 'cancelled', 'unknown')),
    CONSTRAINT ck_usage_events_sent CHECK (sent IN ('yes', 'no', 'unknown')),
    CONSTRAINT ck_usage_events_cost_basis CHECK
        (cost_basis IN ('provider_reported', 'tariff_calculated', 'free_confirmed', 'unknown')),
    CONSTRAINT ck_usage_events_shape CHECK (
        (entry_kind = 'attempt_final' AND attempt_id IS NOT NULL AND correction_of IS NULL
            AND accounting_revision = 1)
        OR (entry_kind = 'adjustment' AND attempt_id IS NOT NULL AND correction_of IS NOT NULL
            AND accounting_revision > 1)
        OR (entry_kind = 'balance_snapshot' AND attempt_id IS NULL AND correction_of IS NULL
            AND kind = 'balance_snapshot')
    ),
    CONSTRAINT ck_usage_events_money CHECK (
        (credits_amount IS NULL OR credits_amount >= 0)
        AND (cost_usd IS NULL OR cost_usd >= 0)
        AND ((credits_amount IS NULL) = (credits_unit IS NULL))
    ),
    CONSTRAINT ck_usage_events_source_price_revisions CHECK (
        (source_revision IS NULL OR source_revision >= 0)
        AND (price_revision IS NULL OR price_revision >= 0)
    ),
    CONSTRAINT ck_usage_events_counts CHECK (
        (tokens_in IS NULL OR tokens_in >= 0)
        AND (tokens_out IS NULL OR tokens_out >= 0)
        AND (cache_read_tokens IS NULL OR cache_read_tokens >= 0)
        AND (cache_write_tokens IS NULL OR cache_write_tokens >= 0)
    ),
    CONSTRAINT ck_usage_events_meta_object CHECK (jsonb_typeof(meta) = 'object'),
    CONSTRAINT ck_usage_events_meta_keys CHECK
        (meta - ARRAY['transport_protocol', 'reported_model', 'reported_model_trust', 'limitations']::text[] = '{}'::jsonb),
    CONSTRAINT ck_usage_events_event_key CHECK (char_length(event_key) BETWEEN 1 AND 512)
)""",
    "CREATE UNIQUE INDEX ux_usage_events_attempt_final ON usage_events (attempt_id) "
    "WHERE entry_kind = 'attempt_final'",
    "CREATE UNIQUE INDEX ux_usage_events_attempt_revision ON usage_events "
    "(attempt_id, accounting_revision) WHERE attempt_id IS NOT NULL",
    "CREATE INDEX ix_usage_events_observed_at ON usage_events (observed_at)",
    """
CREATE TABLE usage_event_keys (
    event_key text PRIMARY KEY,
    event_id uuid NOT NULL,
    event_time timestamptz NOT NULL,
    payload_hash text NOT NULL,
    CONSTRAINT ck_usage_event_keys_key CHECK (char_length(event_key) BETWEEN 1 AND 512),
    CONSTRAINT ck_usage_event_keys_hash CHECK (payload_hash ~ '^[0-9a-f]{64}$')
)""",
    """
CREATE TABLE usage_settlements (
    attempt_id uuid PRIMARY KEY REFERENCES operation_attempts (attempt_id),
    initial_event_id uuid NOT NULL,
    latest_event_id uuid NOT NULL,
    accounting_revision bigint NOT NULL,
    effective_cost_usd numeric(24,12),
    pending_liability_usd numeric(24,12) NOT NULL DEFAULT 0,
    invalidation_evidence_id uuid,
    service text NOT NULL,
    source_id uuid,
    credential_id uuid,
    account_ref text,
    model text,
    agent_role text,
    purpose text NOT NULL,
    kind text NOT NULL,
    paid boolean,
    outcome text,
    initial_sent text NOT NULL,
    tokens_in bigint,
    tokens_out bigint,
    cache_read_tokens bigint,
    cache_write_tokens bigint,
    credits_amount numeric(24,12),
    credits_unit text,
    cost_basis text NOT NULL,
    occurred_at timestamptz NOT NULL,
    incurred_at timestamptz,
    effective_cost_at timestamptz,
    observed_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_usage_settlements_revision CHECK (accounting_revision >= 1),
    CONSTRAINT ck_usage_settlements_amounts CHECK (
        (effective_cost_usd IS NULL OR effective_cost_usd >= 0)
        AND pending_liability_usd >= 0
        AND (credits_amount IS NULL OR credits_amount >= 0)
        AND ((credits_amount IS NULL) = (credits_unit IS NULL))
        AND (effective_cost_usd IS NULL OR effective_cost_at IS NOT NULL)
    ),
    CONSTRAINT ck_usage_settlements_initial_sent CHECK
        (initial_sent IN ('yes', 'no', 'unknown'))
)""",
    "CREATE INDEX ix_usage_settlements_occurred_at ON usage_settlements (occurred_at)",
    "CREATE INDEX ix_usage_settlements_model_time ON usage_settlements (model, occurred_at)",
    "CREATE INDEX ix_usage_settlements_account_time ON usage_settlements (account_ref, occurred_at)",
    "INSERT INTO budget_policies "
    "(scope, revision, currency, \"limit\", window_seconds, enabled, configured) VALUES "
    "('paid_global', 1, 'USD', 50, 86400, true, true), "
    "('consumables', 1, 'USD', NULL, 86400, true, false)",
    "INSERT INTO budget_locks (scope) VALUES ('paid_global'), ('consumables')",
]


def upgrade() -> None:
    ddl.create_monotonic_function(op)
    for statement in _TABLES:
        op.execute(statement)

    # попытка ссылается на реальный резерв: «зарезервировано» нельзя объявить выдуманным UUID
    op.execute(
        "ALTER TABLE operation_attempts ADD CONSTRAINT fk_operation_attempts_reservation "
        "FOREIGN KEY (reservation_id) REFERENCES budget_reservations (reservation_id) "
        "DEFERRABLE INITIALLY DEFERRED"
    )
    ddl.monotonic(op, "budget_policies", "revision")
    ddl.monotonic(op, "budget_reservations", "revision")
    ddl.monotonic(op, "usage_settlements", "accounting_revision")
    ddl.append_only(op, "usage_event_keys")
    ddl.append_only(op, "usage_events")

    ddl.grant_runtime(op, "budget_policies", "SELECT", "UPDATE")
    ddl.grant_runtime(op, "budget_locks", "SELECT", "UPDATE")
    ddl.grant_runtime(op, "budget_reservations", "SELECT", "INSERT", "UPDATE")
    ddl.grant_runtime(op, "reservation_scopes", "SELECT", "INSERT")
    ddl.grant_runtime(op, "usage_event_keys", "SELECT", "INSERT")
    ddl.grant_runtime(op, "usage_events", "SELECT", "INSERT")
    ddl.grant_runtime(op, "usage_settlements", "SELECT", "INSERT", "UPDATE")
