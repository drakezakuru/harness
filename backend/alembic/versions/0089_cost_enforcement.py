"""0089_cost_enforcement: owner toggle for numeric cost limits.

Revision: 0089
Revises: 0088

`roy_feature_flags.screen` previously admitted only four panel screens. The new
cost-enforcement toggle uses the same revisioned feature-flag table, but it is a
control flag, not a fifth navigation screen. Extend the existing constraint;
do not alter historical migrations.
"""
from alembic import op

revision = "0089"
down_revision = "0088"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE roy_feature_flags DROP CONSTRAINT IF EXISTS ck_roy_feature_flags_screen")
    op.execute(
        "ALTER TABLE roy_feature_flags ADD CONSTRAINT ck_roy_feature_flags_screen "
        "CHECK (screen IN ('monitor','queue','settings','audit','cost_enforcement'))"
    )


def downgrade() -> None:
    op.execute("DELETE FROM roy_feature_flags WHERE screen = 'cost_enforcement'")
    op.execute("ALTER TABLE roy_feature_flags DROP CONSTRAINT IF EXISTS ck_roy_feature_flags_screen")
    op.execute(
        "ALTER TABLE roy_feature_flags ADD CONSTRAINT ck_roy_feature_flags_screen "
        "CHECK (screen IN ('monitor','queue','settings','audit'))"
    )
