"""0076: три роли для находок — проверяльщик, забиратель, аудитор.

Пайплайн находки разделён на три этапа (решение владельца 2026-10-20):
1. `finding-researcher` — выясняет всё по офферу, ничего не регистрирует;
2. `finding-claimer` — идёт и забирает (только после одобрения первого);
3. `finding-auditor` — сверяет результат: реально ли получено, что в аккаунте.

Идемпотентно: DROP CONSTRAINT IF EXISTS + ADD CONSTRAINT.
Downgrade возвращает список ролей 0070; он возможен, только если задач с новыми
ролями ещё нет.
"""

from alembic import op

revision = "0076"
down_revision = "0075"
branch_labels = None
depends_on = None

_WITH_FINDINGS = (
    "('researcher', 'finder', 'browser', 'coder', 'claim', 'verify', 'reviewer', 'recruiter', "
    "'designer', 'integrator', 'qa-runner', 'librarian', 'scout', 'vault-keeper', 'deployer', "
    "'backup-keeper', 'coder-clean', 'harness-keeper', 'roy-master', 'ramzes-keeper', 'sentinel', "
    "'gd-writer', 'gd-sound', 'gd-balancer', 'translator', 'editor', 'channel-analyst', 'fixer', "
    "'key-validator', 'pool-keeper', 'acceptance', 'documentalist', 'contenter', 'applier', "
    "'finding-researcher', 'finding-claimer', 'finding-auditor')"
)

_WITHOUT_FINDINGS = (
    "('researcher', 'finder', 'browser', 'coder', 'claim', 'verify', 'reviewer', 'recruiter', "
    "'designer', 'integrator', 'qa-runner', 'librarian', 'scout', 'vault-keeper', 'deployer', "
    "'backup-keeper', 'coder-clean', 'harness-keeper', 'roy-master', 'ramzes-keeper', 'sentinel', "
    "'gd-writer', 'gd-sound', 'gd-balancer', 'translator', 'editor', 'channel-analyst', 'fixer', "
    "'key-validator', 'pool-keeper', 'acceptance', 'documentalist', 'contenter', 'applier')"
)


def upgrade() -> None:
    op.execute("ALTER TABLE tasks DROP CONSTRAINT IF EXISTS ck_tasks_role")
    op.execute(f"ALTER TABLE tasks ADD CONSTRAINT ck_tasks_role CHECK (role IN {_WITH_FINDINGS})")


def downgrade() -> None:
    op.execute("ALTER TABLE tasks DROP CONSTRAINT IF EXISTS ck_tasks_role")
    op.execute(f"ALTER TABLE tasks ADD CONSTRAINT ck_tasks_role CHECK (role IN {_WITHOUT_FINDINGS})")
