"""Настройка модели агента по роли и важности."""

from alembic import op
from swarmdeck.db import ddl

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE agent_model_settings (
    singleton_id smallint PRIMARY KEY DEFAULT 1,
    overrides jsonb NOT NULL DEFAULT '{}'::jsonb,
    revision bigint NOT NULL DEFAULT 1,
    updated_by uuid,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_agent_model_settings_singleton CHECK (singleton_id = 1),
    CONSTRAINT ck_agent_model_settings_overrides_object CHECK (jsonb_typeof(overrides) = 'object'),
    CONSTRAINT ck_agent_model_settings_revision CHECK (revision >= 1)
)""")
    op.execute("INSERT INTO agent_model_settings (singleton_id) VALUES (1)")
    ddl.monotonic(op, "agent_model_settings", "revision")
    ddl.grant_runtime(op, "agent_model_settings", "SELECT", "UPDATE")


def downgrade() -> None:
    op.execute("DROP TABLE agent_model_settings")
