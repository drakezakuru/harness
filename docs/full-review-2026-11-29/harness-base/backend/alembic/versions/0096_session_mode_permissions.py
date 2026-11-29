"""0096_session_mode_permissions: режим сессии и разрешения «раз/всегда/нет» (шаги 3b/3c).

Revision: 0096
Revises: 0095

Старые сессии получают безопасный режим `read_only`. Разрешения хранятся одной таблицей:
запрос владельцу и его решение — это строка; `scope='always'` живёт до смены режима,
`scope='once'` расходуется первым использованием. Откат удаляет таблицу и колонку,
история сессий не затрагивается.
"""
from alembic import op

revision = "0096"
down_revision = "0095"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE chat_sessions ADD COLUMN mode text NOT NULL DEFAULT 'read_only' "
        "CHECK (mode IN ('read_only','plan_only','full_access'))"
    )
    op.execute(
        "CREATE TABLE session_permission_requests ("
        "id uuid PRIMARY KEY, session_id uuid NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE, "
        "action_kind text NOT NULL, reason text NOT NULL DEFAULT '', summary text NOT NULL DEFAULT '', "
        "status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','denied','expired')), "
        "scope text CHECK (scope IN ('once','always')), decided_by uuid, decided_at timestamptz, "
        "consumed_at timestamptz, created_at timestamptz NOT NULL DEFAULT now())"
    )
    op.execute(
        "CREATE INDEX ix_session_permissions_session ON session_permission_requests "
        "(session_id, created_at DESC)"
    )
    op.execute(
        "CREATE INDEX ix_session_permissions_pending ON session_permission_requests (session_id, action_kind) "
        "WHERE status = 'pending'"
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON session_permission_requests TO swarmdeck_runtime")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS session_permission_requests")
    op.execute("ALTER TABLE chat_sessions DROP COLUMN IF EXISTS mode")
