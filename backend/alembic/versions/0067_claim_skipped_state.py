"""Оценщик ценности офферов (offer_evaluator): новое состояние попытки `skipped`.

Офферы, отсеченные оценщиком до браузера (подставные карты, шаги мимо оффера), фиксируются
в claim_attempts как `skipped` — видно в ведомости, чего рой не тратил браузер.
"""

from alembic import op

revision = "0067"
down_revision = "0066"
branch_labels = None
depends_on = None

_STATES = "('planned', 'waiting_owner', 'submitted', 'unknown', 'succeeded', 'failed', 'refused', 'skipped')"
_STATES_OLD = "('planned', 'waiting_owner', 'submitted', 'unknown', 'succeeded', 'failed', 'refused')"


def upgrade() -> None:
    op.execute("ALTER TABLE claim_attempts DROP CONSTRAINT IF EXISTS state")
    op.execute(f"ALTER TABLE claim_attempts ADD CONSTRAINT state CHECK (state IN {_STATES})")


def downgrade() -> None:
    op.execute("ALTER TABLE claim_attempts DROP CONSTRAINT IF EXISTS state")
    op.execute(f"ALTER TABLE claim_attempts ADD CONSTRAINT state CHECK (state IN {_STATES_OLD})")
