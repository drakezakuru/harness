"""ORCH-09: расписания согласованных jobs и журнал их запусков.

Запуск слота уникален по `(job_id, schedule_revision, due_at)`: два тика или два лидера не выполнят слот дважды. Запись, зависшая
в `claimed`, не перезапускается сама (исход неизвестен) — её переводят в `unknown`."""

from alembic import op
from swarmdeck.db import ddl

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

_STATEMENTS = [
    """
CREATE TABLE scheduler_jobs (
    job_id       uuid PRIMARY KEY,
    job_key      text NOT NULL UNIQUE,
    name         text NOT NULL,
    subject      text,
    schedule     jsonb NOT NULL,
    enabled      boolean NOT NULL,
    revision     bigint NOT NULL DEFAULT 1,
    last_due_at  timestamptz NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_scheduler_jobs_revision CHECK (revision >= 1),
    CONSTRAINT ck_scheduler_jobs_name CHECK (name ~ '^[a-z][a-z0-9_]{0,63}$')
)""",
    """
CREATE TABLE scheduler_runs (
    run_id            uuid PRIMARY KEY,
    job_id            uuid NOT NULL REFERENCES scheduler_jobs (job_id),
    schedule_revision bigint NOT NULL,
    due_at            timestamptz NOT NULL,
    status            text NOT NULL,
    detail            text,
    claimed_at        timestamptz NOT NULL DEFAULT now(),
    finished_at       timestamptz,
    CONSTRAINT uq_scheduler_runs_slot UNIQUE (job_id, schedule_revision, due_at),
    CONSTRAINT ck_scheduler_runs_status CHECK (status IN ('claimed', 'succeeded', 'failed', 'unknown'))
)""",
]


def upgrade() -> None:
    for statement in _STATEMENTS:
        op.execute(statement)
    ddl.monotonic(op, "scheduler_jobs", "revision")
    ddl.grant_runtime(op, "scheduler_jobs", "SELECT", "INSERT", "UPDATE")
    ddl.grant_runtime(op, "scheduler_runs", "SELECT", "INSERT", "UPDATE")
