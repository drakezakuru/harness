"""Все роли архитектуры 2026-10-17: constraint ck_tasks_role расширен.

До этой миграции задачи могли создаваться только для 9 старых ролей — новые 19 падали
на `Role(role_value)` / constraint (находка F-01 ревью безопасности).
"""

from alembic import op

revision = "0065"
down_revision = "0064"
branch_labels = None
depends_on = None

_NEW = "('researcher', 'finder', 'browser', 'coder', 'claim', 'verify', 'reviewer', 'recruiter', 'designer', 'integrator', 'qa-runner', 'librarian', 'scout', 'vault-keeper', 'deployer', 'backup-keeper', 'coder-clean', 'harness-keeper', 'roy-master', 'ramzes-keeper', 'sentinel', 'gd-writer', 'gd-sound', 'gd-balancer', 'translator', 'editor', 'channel-analyst', 'fixer', 'key-validator')"


def upgrade() -> None:
    op.execute("ALTER TABLE tasks DROP CONSTRAINT IF EXISTS ck_tasks_role")
    op.execute(f"ALTER TABLE tasks ADD CONSTRAINT ck_tasks_role CHECK (role IN {_NEW})")


def downgrade() -> None:
    op.execute("ALTER TABLE tasks DROP CONSTRAINT IF EXISTS ck_tasks_role")
    op.execute("ALTER TABLE tasks ADD CONSTRAINT ck_tasks_role CHECK (role IN "
               "('researcher','finder','browser','coder','claim','verify','reviewer','recruiter','designer'))")
