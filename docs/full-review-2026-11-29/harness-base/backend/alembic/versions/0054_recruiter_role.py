"""Роль `recruiter`: раздаёт сырую задачу исполнителям и собирает сводку на ревью."""

from alembic import op

revision = "0054"
down_revision = "0053"
branch_labels = None
depends_on = None

_OLD = "('researcher', 'finder', 'browser', 'coder', 'claim', 'verify', 'reviewer')"
_NEW = "('researcher', 'finder', 'browser', 'coder', 'claim', 'verify', 'reviewer', 'recruiter')"


def upgrade() -> None:
    op.execute("ALTER TABLE tasks DROP CONSTRAINT ck_tasks_role")
    op.execute(f"ALTER TABLE tasks ADD CONSTRAINT ck_tasks_role CHECK (role IN {_NEW})")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM tasks WHERE role = 'recruiter') THEN
            RAISE EXCEPTION 'downgrade 0054 невозможен: есть задачи роли recruiter (удалите их вручную после копии)';
        END IF; END $$""")
    op.execute("ALTER TABLE tasks DROP CONSTRAINT ck_tasks_role")
    op.execute(f"ALTER TABLE tasks ADD CONSTRAINT ck_tasks_role CHECK (role IN {_OLD})")
