"""Лимиты агента из панели: шаги цикла и предел ответа модели (NULL — значение из env)."""

from alembic import op
from swarmdeck.db import ddl

revision = "0045"
down_revision = "0044"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE agent_limit_settings (
    singleton_id smallint PRIMARY KEY DEFAULT 1,
    max_steps integer,
    max_tokens integer,
    revision bigint NOT NULL DEFAULT 1,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_agent_limit_settings_singleton CHECK (singleton_id = 1),
    CONSTRAINT ck_agent_limit_settings_steps CHECK (max_steps IS NULL OR max_steps BETWEEN 10 AND 5000),
    CONSTRAINT ck_agent_limit_settings_tokens CHECK (max_tokens IS NULL OR max_tokens BETWEEN 256 AND 32768),
    CONSTRAINT ck_agent_limit_settings_revision CHECK (revision >= 1)
)""")
    op.execute("INSERT INTO agent_limit_settings (singleton_id) VALUES (1)")
    ddl.monotonic(op, "agent_limit_settings", "revision")
    ddl.grant_runtime(op, "agent_limit_settings", "SELECT", "UPDATE")


def downgrade() -> None:
    op.execute("DROP TABLE agent_limit_settings")
