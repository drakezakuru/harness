"""stop: реестр участников СТОП, барьеры остановки и подтверждения (C15); system_id окружения.

Не более одного активного барьера (не снятого resume). Подтверждения принимаются только на эпоху
остановки барьера; участников нельзя «исключить ради pass» — реестр правит только служебная
настройка, а недоконфигурированный обязательный участник даёт degraded.
"""

from alembic import op
from swarmdeck.db import ddl

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

_TABLES = [
    "ALTER TABLE system_control ADD COLUMN system_id uuid NOT NULL DEFAULT gen_random_uuid()",
    """
CREATE TABLE stop_participants (
    name       text PRIMARY KEY,
    required   boolean NOT NULL DEFAULT true,
    configured boolean NOT NULL DEFAULT false,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_stop_participants_name CHECK (name ~ '^[a-z][a-z0-9_]{1,40}$')
)""",
    "INSERT INTO stop_participants (name, required, configured) VALUES "
    "('gateway', true, false), ('sandbox_actuator', true, false), "
    "('agent_runtime', true, false), ('browser_broker', false, false)",
    """
CREATE TABLE stop_barriers (
    barrier_id            uuid PRIMARY KEY,
    revision              bigint NOT NULL DEFAULT 1,
    stop_epoch            bigint NOT NULL,
    restore_epoch         bigint NOT NULL,
    reason                text NOT NULL,
    state                 text NOT NULL,
    requested_at          timestamptz NOT NULL DEFAULT now(),
    completed_at          timestamptz,
    deadline_at           timestamptz NOT NULL,
    required_participants text[] NOT NULL,
    system_hold_id        uuid NOT NULL,
    resumed_at            timestamptz,
    CONSTRAINT uq_stop_barriers_epoch UNIQUE (stop_epoch),
    CONSTRAINT ck_stop_barriers_revision CHECK (revision >= 1),
    CONSTRAINT ck_stop_barriers_epochs CHECK (stop_epoch >= 1 AND restore_epoch >= 0),
    CONSTRAINT ck_stop_barriers_reason CHECK (reason IN
        ('owner_stop', 'autostop_cost', 'autostop_policy', 'authority_loss')),
    CONSTRAINT ck_stop_barriers_state CHECK (state IN
        ('requested', 'in_progress', 'stopped', 'degraded')),
    CONSTRAINT ck_stop_barriers_completed CHECK (
        (state IN ('requested', 'in_progress')) = (completed_at IS NULL)),
    CONSTRAINT ck_stop_barriers_resume CHECK (resumed_at IS NULL OR state = 'stopped')
)""",
    "CREATE UNIQUE INDEX ux_stop_barriers_active ON stop_barriers ((true)) WHERE resumed_at IS NULL",
    """
CREATE TABLE stop_acks (
    barrier_id      uuid NOT NULL REFERENCES stop_barriers (barrier_id),
    participant     text NOT NULL REFERENCES stop_participants (name),
    stop_epoch      bigint NOT NULL,
    state           text NOT NULL,
    pending_refs    uuid[] NOT NULL DEFAULT '{}',
    acknowledged_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (barrier_id, participant),
    CONSTRAINT ck_stop_acks_state CHECK (state IN ('stopped', 'degraded'))
)""",
]


def upgrade() -> None:
    for statement in _TABLES:
        op.execute(statement)
    ddl.monotonic(op, "stop_barriers", "revision")
    ddl.grant_runtime(op, "stop_participants", "SELECT", "UPDATE")
    ddl.grant_runtime(op, "stop_barriers", "SELECT", "INSERT", "UPDATE")
    ddl.grant_runtime(op, "stop_acks", "SELECT", "INSERT", "UPDATE")
