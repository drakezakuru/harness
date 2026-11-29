"""C08/C09: transactional outbox, fenced delivery и commit-safe feed (DB-04)."""

from alembic import op
from swarmdeck.db import ddl

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

_TABLES = (
    """
CREATE TABLE feed_counters (
    feed_id     text PRIMARY KEY,
    generation  bigint NOT NULL DEFAULT 1,
    last_seq    bigint NOT NULL DEFAULT 0,
    CONSTRAINT ck_feed_counters_feed_id CHECK (feed_id = 'system'),
    CONSTRAINT ck_feed_counters_generation CHECK (generation >= 1),
    CONSTRAINT ck_feed_counters_last_seq CHECK (last_seq >= 0)
)""",
    "INSERT INTO feed_counters (feed_id) VALUES ('system')",
    """
CREATE TABLE feed_events (
    feed_id          text NOT NULL REFERENCES feed_counters (feed_id),
    seq              bigint NOT NULL,
    event_id         uuid NOT NULL,
    event_type       text NOT NULL,
    entity_type      text NOT NULL,
    entity_id        uuid NOT NULL,
    entity_revision  bigint NOT NULL,
    occurred_at      timestamptz NOT NULL DEFAULT now(),
    task_id          uuid,
    run_id           uuid,
    correlation_id   uuid NOT NULL,
    payload          jsonb NOT NULL,
    CONSTRAINT pk_feed_events PRIMARY KEY (feed_id, seq),
    CONSTRAINT uq_feed_events_event_id UNIQUE (event_id),
    CONSTRAINT ck_feed_events_seq CHECK (seq >= 1),
    CONSTRAINT ck_feed_events_revision CHECK (entity_revision >= 1)
)""",
    "CREATE INDEX ix_feed_events_task_seq ON feed_events (feed_id, task_id, seq)",
    "CREATE INDEX ix_feed_events_run_seq ON feed_events (feed_id, run_id, seq)",
    "CREATE INDEX ix_feed_events_retention ON feed_events (feed_id, occurred_at, seq)",
    """
CREATE TABLE outbox_events (
    event_id         uuid PRIMARY KEY,
    type             text NOT NULL,
    schema_version   text NOT NULL,
    entity_type      text NOT NULL,
    entity_id        uuid NOT NULL,
    entity_revision  bigint NOT NULL,
    occurred_at      timestamptz NOT NULL DEFAULT now(),
    payload_ref      uuid,
    artifact_ids     uuid[] NOT NULL DEFAULT '{}',
    correlation_id   uuid NOT NULL,
    CONSTRAINT ck_outbox_events_revision CHECK (entity_revision >= 1)
)""",
    """
CREATE TABLE outbox_deliveries (
    event_id            uuid NOT NULL REFERENCES outbox_events (event_id) ON DELETE CASCADE,
    consumer            text NOT NULL,
    state               text NOT NULL DEFAULT 'pending',
    attempt_no          integer NOT NULL DEFAULT 0,
    available_at        timestamptz NOT NULL DEFAULT now(),
    lease_id            uuid,
    lease_epoch         bigint NOT NULL DEFAULT 0,
    lease_expires_at    timestamptz,
    last_error_code     text,
    remote_message_ref  text,
    CONSTRAINT pk_outbox_deliveries PRIMARY KEY (event_id, consumer),
    CONSTRAINT ck_outbox_deliveries_consumer CHECK (consumer IN ('telegram', 'jsonl')),
    CONSTRAINT ck_outbox_deliveries_state CHECK
        (state IN ('pending', 'inflight', 'delivered', 'dead_letter')),
    CONSTRAINT ck_outbox_deliveries_attempt CHECK (attempt_no >= 0),
    CONSTRAINT ck_outbox_deliveries_lease_epoch CHECK (lease_epoch >= 0),
    CONSTRAINT ck_outbox_deliveries_lease CHECK (
        (state = 'inflight') = (lease_id IS NOT NULL AND lease_expires_at IS NOT NULL)
        AND (lease_id IS NULL) = (lease_expires_at IS NULL))
)""",
    "CREATE INDEX ix_outbox_deliveries_claim ON outbox_deliveries "
    "(consumer, available_at, event_id) WHERE state = 'pending'",
    "CREATE INDEX ix_outbox_deliveries_expired ON outbox_deliveries "
    "(lease_expires_at, event_id, consumer) WHERE state = 'inflight'",
)

_RETENTION_GUARDS = """
CREATE OR REPLACE FUNCTION swarmdeck_outbox_event_guard() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  IF TG_OP = 'UPDATE' THEN
    RAISE EXCEPTION 'swarmdeck: outbox event неизменяем' USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  IF current_user <> 'swarmdeck_retention'
     OR OLD.occurred_at >= clock_timestamp() - interval '30 days'
     OR EXISTS (
       SELECT 1 FROM outbox_deliveries d
       WHERE d.event_id = OLD.event_id AND d.state <> 'delivered'
     ) THEN
    RAISE EXCEPTION 'swarmdeck: outbox event нельзя удалить' USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN OLD;
END
$fn$;

CREATE OR REPLACE FUNCTION swarmdeck_outbox_delivery_delete_guard() RETURNS trigger LANGUAGE plpgsql AS $fn$
DECLARE event_time timestamptz;
BEGIN
  IF pg_trigger_depth() > 1 THEN
    RETURN OLD;
  END IF;
  IF current_user <> 'swarmdeck_retention' OR OLD.state <> 'delivered' THEN
    RAISE EXCEPTION 'swarmdeck: delivery нельзя удалить' USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  SELECT occurred_at INTO event_time FROM outbox_events WHERE event_id = OLD.event_id;
  IF FOUND AND event_time >= clock_timestamp() - interval '30 days' THEN
    RAISE EXCEPTION 'swarmdeck: delivery ещё не устарела' USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN OLD;
END
$fn$;

CREATE OR REPLACE FUNCTION swarmdeck_feed_event_guard() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  IF TG_OP = 'UPDATE' THEN
    RAISE EXCEPTION 'swarmdeck: feed event неизменяем' USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  IF current_user <> 'swarmdeck_retention'
     OR OLD.occurred_at >= clock_timestamp() - interval '30 days'
     OR EXISTS (
       SELECT 1 FROM outbox_deliveries d
       WHERE d.event_id = OLD.event_id AND d.state <> 'delivered'
     ) THEN
    RAISE EXCEPTION 'swarmdeck: feed event нельзя удалить' USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN OLD;
END
$fn$;

CREATE TRIGGER outbox_events_immutable BEFORE UPDATE OR DELETE ON outbox_events
FOR EACH ROW EXECUTE FUNCTION swarmdeck_outbox_event_guard();
CREATE TRIGGER outbox_deliveries_retention BEFORE DELETE ON outbox_deliveries
FOR EACH ROW EXECUTE FUNCTION swarmdeck_outbox_delivery_delete_guard();
CREATE TRIGGER feed_events_immutable BEFORE UPDATE OR DELETE ON feed_events
FOR EACH ROW EXECUTE FUNCTION swarmdeck_feed_event_guard();
"""


def upgrade() -> None:
    ddl.create_monotonic_function(op)
    for statement in _TABLES:
        op.execute(statement)

    ddl.monotonic(op, "feed_counters", "generation", "last_seq")
    ddl.monotonic(op, "outbox_deliveries", "lease_epoch")
    op.execute(_RETENTION_GUARDS)

    ddl.grant_runtime(op, "feed_counters", "SELECT", "UPDATE")
    ddl.grant_runtime(op, "feed_events", "SELECT", "INSERT")
    ddl.grant_runtime(op, "outbox_events", "SELECT", "INSERT")
    ddl.grant_runtime(op, "outbox_deliveries", "SELECT", "INSERT", "UPDATE")
    for table in ("feed_counters", "feed_events", "outbox_events", "outbox_deliveries"):
        ddl.grant_retention(op, table, "SELECT")
    for table in ("feed_events", "outbox_events", "outbox_deliveries"):
        ddl.grant_retention(op, table, "DELETE")
