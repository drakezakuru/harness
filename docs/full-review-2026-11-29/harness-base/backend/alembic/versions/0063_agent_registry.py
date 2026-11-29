"""Реестр агентов (agent-registry): таблица `agent_registry` для живого экрана «Рой».

Любой запуск (roy-bash / backend / scheduler / event-bus) регистрируется; пульс, стоп и steer
читаются/пишутся через сервис `services/agent_registry.py`.
"""

from alembic import op

revision = "0063"
down_revision = "0062"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE IF NOT EXISTS agent_registry (
    agent_id      uuid PRIMARY KEY,
    name          text NOT NULL,
    role          text NOT NULL,
    goal          text NOT NULL DEFAULT '',
    launch_method text NOT NULL,
    status        text NOT NULL,
    task_id       uuid,
    log_path      text,
    pid           integer,
    heartbeat_at  timestamptz,
    registered_at timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    finished_at   timestamptz,
    last_steer_at timestamptz,
    revision      bigint NOT NULL DEFAULT 1,
    CONSTRAINT ck_agent_registry_launch CHECK (launch_method IN ('roy-bash', 'backend', 'scheduler', 'event-bus')),
    CONSTRAINT ck_agent_registry_status CHECK (status IN ('queued', 'running', 'stopping', 'stopped', 'done', 'failed')),
    CONSTRAINT ck_agent_registry_revision CHECK (revision >= 1)
)
""")
    op.execute("CREATE INDEX IF NOT EXISTS ix_agent_registry_status ON agent_registry (status)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_agent_registry_heartbeat ON agent_registry (heartbeat_at)")
    op.execute("GRANT SELECT, INSERT, UPDATE ON agent_registry TO swarmdeck_runtime")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS agent_registry")
