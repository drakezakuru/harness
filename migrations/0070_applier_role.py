"""a14-applier: роль `applier` в ck_tasks_role.

Положить в `backend/alembic/versions/0070_applier_role.py`.
Ревизия 0070 продолжает текущую голову 0069 (`0069_roy_integration`); номера 0067/0068/0069
уже заняты. Downgrade вернёт список ролей 0066; он возможен только если задач с role='applier' ещё нет.
"""

from alembic import op

revision = "0070_applier"
down_revision = "0069"
branch_labels = None
depends_on = None

_WITH_APPLIER = (
    "('researcher', 'finder', 'browser', 'coder', 'claim', 'verify', 'reviewer', 'recruiter', "
    "'designer', 'integrator', 'qa-runner', 'librarian', 'scout', 'vault-keeper', 'deployer', "
    "'backup-keeper', 'coder-clean', 'harness-keeper', 'roy-master', 'ramzes-keeper', 'sentinel', "
    "'gd-writer', 'gd-sound', 'gd-balancer', 'translator', 'editor', 'channel-analyst', 'fixer', "
    "'key-validator', 'pool-keeper', 'acceptance', 'documentalist', 'contenter', 'applier')"
)

_WITHOUT_APPLIER = (
    "('researcher', 'finder', 'browser', 'coder', 'claim', 'verify', 'reviewer', 'recruiter', "
    "'designer', 'integrator', 'qa-runner', 'librarian', 'scout', 'vault-keeper', 'deployer', "
    "'backup-keeper', 'coder-clean', 'harness-keeper', 'roy-master', 'ramzes-keeper', 'sentinel', "
    "'gd-writer', 'gd-sound', 'gd-balancer', 'translator', 'editor', 'channel-analyst', 'fixer', "
    "'key-validator', 'pool-keeper', 'acceptance', 'documentalist', 'contenter')"
)


def upgrade() -> None:
    op.execute("ALTER TABLE tasks DROP CONSTRAINT IF EXISTS ck_tasks_role")
    op.execute(f"ALTER TABLE tasks ADD CONSTRAINT ck_tasks_role CHECK (role IN {_WITH_APPLIER})")


def downgrade() -> None:
    op.execute("ALTER TABLE tasks DROP CONSTRAINT IF EXISTS ck_tasks_role")
    op.execute(f"ALTER TABLE tasks ADD CONSTRAINT ck_tasks_role CHECK (role IN {_WITHOUT_APPLIER})")