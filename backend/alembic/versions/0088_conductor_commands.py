"""0088: owner/session-bound durable chat commands; C04 remains the call ledger."""
from alembic import op

revision = "0088"
down_revision = "0087"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE conductor_commands (
        owner_id uuid NOT NULL,
        command_id uuid NOT NULL,
        session_id uuid NOT NULL REFERENCES chat_sessions(id),
        payload_hash text NOT NULL,
        input_message_id uuid NOT NULL UNIQUE REFERENCES chat_messages(id),
        operation_id uuid NOT NULL UNIQUE REFERENCES external_operations(operation_id),
        attempt_id uuid NOT NULL UNIQUE REFERENCES operation_attempts(attempt_id),
        confirm_mode text NOT NULL,
        messages jsonb NOT NULL,
        state text NOT NULL CHECK (state IN ('prepared','configuration_blocked','dispatched','unknown','received','succeeded')),
        reason text,
        source_snapshot jsonb,
        raw_reply text,
        result jsonb,
        created_at timestamptz NOT NULL DEFAULT now(),
        CHECK ((state IN ('received','succeeded')) = (raw_reply IS NOT NULL)),
        CHECK ((state = 'succeeded') = (result IS NOT NULL)),
        CHECK ((state IN ('dispatched','unknown','received','succeeded')) = (source_snapshot IS NOT NULL)),
        PRIMARY KEY (owner_id, command_id)
    );
    CREATE INDEX ix_conductor_commands_session ON conductor_commands(session_id, created_at);
    CREATE FUNCTION conductor_command_guard() RETURNS trigger LANGUAGE plpgsql AS $fn$
    BEGIN
        IF TG_OP = 'DELETE' THEN RAISE EXCEPTION 'chat command history cannot be deleted'; END IF;
        IF (to_jsonb(NEW) - ARRAY['state','reason','source_snapshot','raw_reply','result'])
           IS DISTINCT FROM
           (to_jsonb(OLD) - ARRAY['state','reason','source_snapshot','raw_reply','result']) THEN
            RAISE EXCEPTION 'chat command identity is immutable';
        END IF;
        IF OLD.state IN ('configuration_blocked','unknown','succeeded')
           OR NOT ((OLD.state = 'prepared' AND NEW.state IN ('configuration_blocked','dispatched'))
                OR (OLD.state = 'dispatched' AND NEW.state IN ('unknown','received'))
                OR (OLD.state = 'received' AND NEW.state = 'succeeded')) THEN
            RAISE EXCEPTION 'invalid chat command transition';
        END IF;
        IF OLD.source_snapshot IS NOT NULL AND NEW.source_snapshot IS DISTINCT FROM OLD.source_snapshot THEN
            RAISE EXCEPTION 'chat source snapshot is immutable';
        END IF;
        IF OLD.raw_reply IS NOT NULL AND NEW.raw_reply IS DISTINCT FROM OLD.raw_reply THEN
            RAISE EXCEPTION 'chat reply is immutable';
        END IF;
        RETURN NEW;
    END $fn$;
    CREATE TRIGGER conductor_commands_guard BEFORE UPDATE OR DELETE ON conductor_commands
        FOR EACH ROW EXECUTE FUNCTION conductor_command_guard();
    GRANT SELECT, INSERT, UPDATE ON conductor_commands TO swarmdeck_runtime;
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE conductor_commands IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().exec_driver_sql("SELECT EXISTS (SELECT 1 FROM conductor_commands)").scalar():
        raise RuntimeError("conductor_commands contains history: downgrade refused")
    op.execute("DROP TABLE conductor_commands; DROP FUNCTION conductor_command_guard()")
