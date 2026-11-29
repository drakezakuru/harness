"""0092_decision_history: история решений владельца (approvals, asks, cancel) + одноразовый бэкфилл.

Revision: 0092
Revises: 0091

Бэкфилл читает owner_approvals, claim_attempts и tasks (cancelled) и не меняет источники.
Откат: удалить таблицу; источники не затрагиваются.
"""
from alembic import op

revision = "0092"
down_revision = "0091"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE TABLE decision_history ("
        "id uuid PRIMARY KEY, project_id uuid, subject_kind text NOT NULL, subject_id uuid NOT NULL, "
        "action text NOT NULL, actor_id uuid, payload jsonb NOT NULL DEFAULT '{}'::jsonb, "
        "created_at timestamptz NOT NULL DEFAULT clock_timestamp(), "
        "CONSTRAINT uq_decision_history_event UNIQUE (subject_kind, subject_id, action, created_at))"
    )
    op.execute("CREATE INDEX ix_decision_history_project ON decision_history (project_id, created_at DESC)")
    op.execute("CREATE INDEX ix_decision_history_created ON decision_history (created_at DESC, id)")
    op.execute("GRANT SELECT, INSERT ON decision_history TO swarmdeck_runtime")
    op.execute(
        "INSERT INTO decision_history (id, project_id, subject_kind, subject_id, action, actor_id, payload, created_at) "
        "SELECT gen_random_uuid(), NULL, 'approval', approval_id, status, owner_id, "
        "jsonb_build_object('action_kind', action_kind, 'backfill', true), COALESCE(decided_at, updated_at) "
        "FROM owner_approvals WHERE status IN ('approved','rejected','revoked') ON CONFLICT DO NOTHING"
    )
    op.execute(
        "INSERT INTO decision_history (id, project_id, subject_kind, subject_id, action, actor_id, payload, created_at) "
        "SELECT gen_random_uuid(), CASE WHEN params->>'project_id' ~ '^[0-9a-f-]{36}$' THEN (params->>'project_id')::uuid END, "
        "'task', id, 'cancelled', created_by, jsonb_build_object('role', role, 'backfill', true), updated_at "
        "FROM tasks WHERE state = 'cancelled' ON CONFLICT DO NOTHING"
    )
    op.execute(
        "INSERT INTO decision_history (id, project_id, subject_kind, subject_id, action, actor_id, payload, created_at) "
        "SELECT gen_random_uuid(), NULL, 'claim', claim_id, state, owner_id, "
        "jsonb_build_object('finding_id', finding_id::text, 'route', route, 'backfill', true), updated_at "
        "FROM claim_attempts ON CONFLICT DO NOTHING"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS decision_history")
