"""Роль `designer`: дизайн панели/вёрстка/макеты (модель по умолчанию kimi-k3)."""

from alembic import op

revision = "0061"
down_revision = "0060"
branch_labels = None
depends_on = None

_OLD = "('researcher', 'finder', 'browser', 'coder', 'claim', 'verify', 'reviewer', 'recruiter')"
_NEW = "('researcher', 'finder', 'browser', 'coder', 'claim', 'verify', 'reviewer', 'recruiter', 'designer')"


def upgrade() -> None:
    op.execute("ALTER TABLE tasks DROP CONSTRAINT ck_tasks_role")
    op.execute(f"ALTER TABLE tasks ADD CONSTRAINT ck_tasks_role CHECK (role IN {_NEW})")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM tasks WHERE role = 'designer') THEN
            RAISE EXCEPTION 'downgrade 0061 невозможен: есть задачи роли designer';
        END IF; END $$""")
    op.execute("ALTER TABLE tasks DROP CONSTRAINT ck_tasks_role")
    op.execute(f"ALTER TABLE tasks ADD CONSTRAINT ck_tasks_role CHECK (role IN {_OLD})")
