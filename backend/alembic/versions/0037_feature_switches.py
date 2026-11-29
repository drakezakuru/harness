"""Переключатели возможностей владельца: поиск, браузер, песочницы (только «выключено владельцем»)."""

from alembic import op
from swarmdeck.db import ddl

revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE feature_switches (
    singleton_id smallint PRIMARY KEY DEFAULT 1,
    disabled jsonb NOT NULL DEFAULT '[]'::jsonb,
    revision bigint NOT NULL DEFAULT 1,
    updated_by uuid,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_feature_switches_singleton CHECK (singleton_id = 1),
    CONSTRAINT ck_feature_switches_disabled_array CHECK (jsonb_typeof(disabled) = 'array'),
    CONSTRAINT ck_feature_switches_revision CHECK (revision >= 1)
)""")
    op.execute("INSERT INTO feature_switches (singleton_id) VALUES (1)")
    ddl.monotonic(op, "feature_switches", "revision")
    ddl.grant_runtime(op, "feature_switches", "SELECT", "UPDATE")


def downgrade() -> None:
    op.execute("DROP TABLE feature_switches")
