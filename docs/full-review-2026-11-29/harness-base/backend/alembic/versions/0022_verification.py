"""C11 (VERIFY-01/04): запросы ручной сверки моделей и их наблюдения. Автозапуска нет: запрос создаёт только команда владельца."""

from alembic import op
from swarmdeck.db import ddl

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
CREATE TABLE verification_requests (
    request_id        uuid PRIMARY KEY,
    revision          bigint NOT NULL DEFAULT 1,
    owner_id          uuid NOT NULL,
    command_id        uuid NOT NULL UNIQUE,
    state             text NOT NULL,
    selections        jsonb NOT NULL,
    budget_limit_usd  numeric(24,12),
    method_version    text NOT NULL,
    error             text,
    created_at        timestamptz NOT NULL DEFAULT now(),
    finished_at       timestamptz,
    CONSTRAINT ck_verification_requests_state CHECK (state IN ('queued', 'running', 'completed', 'failed')),
    CONSTRAINT ck_verification_requests_revision CHECK (revision >= 1),
    CONSTRAINT ck_verification_requests_budget CHECK (budget_limit_usd IS NULL OR budget_limit_usd >= 0)
)"""
    )
    op.execute(
        """
CREATE TABLE verification_observations (
    check_id     uuid PRIMARY KEY,
    request_id   uuid NOT NULL REFERENCES verification_requests (request_id),
    source_id    uuid NOT NULL,
    alias        text NOT NULL,
    verdict      text NOT NULL,
    data         jsonb NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_verification_observations_verdict CHECK (verdict IN ('resembles', 'discrepancies', 'insufficient_evidence'))
)"""
    )
    op.execute("CREATE INDEX ix_verification_observations_request ON verification_observations (request_id)")
    ddl.monotonic(op, "verification_requests", "revision")
    ddl.append_only(op, "verification_observations")
    ddl.grant_runtime(op, "verification_requests", "SELECT", "INSERT", "UPDATE")
    ddl.grant_runtime(op, "verification_observations", "SELECT", "INSERT")
