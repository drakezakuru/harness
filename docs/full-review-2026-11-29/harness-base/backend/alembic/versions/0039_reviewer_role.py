"""Роль `reviewer` (Э3a): системная задача проверки отчётов researcher/finder."""

from alembic import op

revision = "0039"
down_revision = "0038"
branch_labels = None
depends_on = None

_OLD = "('researcher', 'finder', 'browser', 'coder', 'claim', 'verify')"
_NEW = "('researcher', 'finder', 'browser', 'coder', 'claim', 'verify', 'reviewer')"


def upgrade() -> None:
    op.execute("ALTER TABLE tasks DROP CONSTRAINT ck_tasks_role")
    op.execute(f"ALTER TABLE tasks ADD CONSTRAINT ck_tasks_role CHECK (role IN {_NEW})")


def downgrade() -> None:
    # задачи ревью — часть истории (события, журналы ссылаются на них): молча стирать их нельзя
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM tasks WHERE role = 'reviewer') THEN
            RAISE EXCEPTION 'downgrade 0039 невозможен: есть задачи роли reviewer (удалите их вручную после копии)';
        END IF; END $$""")
    op.execute("ALTER TABLE tasks DROP CONSTRAINT ck_tasks_role")
    op.execute(f"ALTER TABLE tasks ADD CONSTRAINT ck_tasks_role CHECK (role IN {_OLD})")
