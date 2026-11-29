"""0077: две служебные роли JEV — судья действий и аудитор решений.

Решение владельца 2026-10-20: JEV проверяет опасные действия и каждый 15-й шаг цикла,
вердикты разбирает отдельная роль. Роли добавлены к списку 0076.

Идемпотентно: DROP CONSTRAINT IF EXISTS + ADD CONSTRAINT.
Downgrade возвращает список ролей 0076; он возможен, только если задач с новыми ролями ещё нет.
"""

from alembic import op

revision = "0077"
down_revision = "0076"
branch_labels = None
depends_on = None

_WITH_JUDGE = (
    "('researcher', 'finder', 'browser', 'coder', 'claim', 'verify', 'reviewer', 'recruiter', "
    "'designer', 'integrator', 'qa-runner', 'librarian', 'scout', 'vault-keeper', 'deployer', "
    "'backup-keeper', 'coder-clean', 'harness-keeper', 'roy-master', 'ramzes-keeper', 'sentinel', "
    "'gd-writer', 'gd-sound', 'gd-balancer', 'translator', 'editor', 'channel-analyst', 'fixer', "
    "'key-validator', 'pool-keeper', 'acceptance', 'documentalist', 'contenter', 'applier', "
    "'finding-researcher', 'finding-claimer', 'finding-auditor', 'action-judge', 'decision-auditor')"
)

_WITHOUT_JUDGE = (
    "('researcher', 'finder', 'browser', 'coder', 'claim', 'verify', 'reviewer', 'recruiter', "
    "'designer', 'integrator', 'qa-runner', 'librarian', 'scout', 'vault-keeper', 'deployer', "
    "'backup-keeper', 'coder-clean', 'harness-keeper', 'roy-master', 'ramzes-keeper', 'sentinel', "
    "'gd-writer', 'gd-sound', 'gd-balancer', 'translator', 'editor', 'channel-analyst', 'fixer', "
    "'key-validator', 'pool-keeper', 'acceptance', 'documentalist', 'contenter', 'applier', "
    "'finding-researcher', 'finding-claimer', 'finding-auditor')"
)


def upgrade() -> None:
    op.execute("ALTER TABLE tasks DROP CONSTRAINT IF EXISTS ck_tasks_role")
    op.execute(f"ALTER TABLE tasks ADD CONSTRAINT ck_tasks_role CHECK (role IN {_WITH_JUDGE})")


def downgrade() -> None:
    op.execute("ALTER TABLE tasks DROP CONSTRAINT IF EXISTS ck_tasks_role")
    op.execute(f"ALTER TABLE tasks ADD CONSTRAINT ck_tasks_role CHECK (role IN {_WITHOUT_JUDGE})")
