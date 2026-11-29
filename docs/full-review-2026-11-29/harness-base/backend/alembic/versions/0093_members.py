"""0093_members: учётные записи приглашённых и наблюдателей, приглашения, доступ к сессиям чата, их cookie-сессии.

Revision: 0093
Revises: 0092

Владелец не затрагивается. Откат удаляет только новые таблицы.
"""
from alembic import op

revision = "0093"
down_revision = "0092"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE TABLE members ("
        "id uuid PRIMARY KEY, login text NOT NULL UNIQUE CHECK (length(login) BETWEEN 3 AND 64), "
        "password_hash text NOT NULL, observer boolean NOT NULL DEFAULT false, created_by uuid NOT NULL, "
        "created_at timestamptz NOT NULL DEFAULT now(), disabled_at timestamptz)"
    )
    op.execute(
        "CREATE TABLE member_invitations ("
        "id uuid PRIMARY KEY, token_hash text NOT NULL UNIQUE, "
        "session_id uuid REFERENCES chat_sessions(id) ON DELETE CASCADE, "
        "access text NOT NULL CHECK (access IN ('write', 'observe')), inviter_id uuid NOT NULL, "
        "expires_at timestamptz NOT NULL, accepted_by uuid REFERENCES members(id) ON DELETE SET NULL, "
        "accepted_at timestamptz, revoked_at timestamptz, created_at timestamptz NOT NULL DEFAULT now(), "
        "CHECK ((access = 'observe') = (session_id IS NULL)))"
    )
    op.execute(
        "CREATE TABLE member_grants ("
        "member_id uuid NOT NULL REFERENCES members(id) ON DELETE CASCADE, "
        "session_id uuid NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE, "
        "invited_by uuid NOT NULL, created_at timestamptz NOT NULL DEFAULT now(), revoked_at timestamptz, "
        "PRIMARY KEY (member_id, session_id))"
    )
    op.execute("CREATE INDEX ix_member_grants_session ON member_grants (session_id) WHERE revoked_at IS NULL")
    op.execute(
        "CREATE TABLE member_login_sessions ("
        "session_id uuid PRIMARY KEY, member_id uuid NOT NULL REFERENCES members(id) ON DELETE CASCADE, "
        "token_hash text NOT NULL UNIQUE, created_at timestamptz NOT NULL DEFAULT now(), "
        "last_seen_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz NOT NULL, revoked_at timestamptz)"
    )
    op.execute("CREATE INDEX ix_member_login_sessions_member ON member_login_sessions (member_id) WHERE revoked_at IS NULL")
    for table in ("members", "member_invitations", "member_grants", "member_login_sessions"):
        op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO swarmdeck_runtime")


def downgrade() -> None:
    for table in ("member_login_sessions", "member_grants", "member_invitations", "members"):
        op.execute(f"DROP TABLE IF EXISTS {table}")
