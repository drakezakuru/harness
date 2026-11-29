"""Вход владельца в панель: пароль (argon2id), cookie-сессии, журнал попыток входа."""

from alembic import op
from swarmdeck.db import ddl

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None

_STATEMENTS = [
    """
CREATE TABLE owner_credentials (
    owner_id       uuid PRIMARY KEY,
    password_hash  text NOT NULL,
    revision       bigint NOT NULL DEFAULT 1,
    updated_at     timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_owner_credentials_revision CHECK (revision >= 1)
)""",
    """
CREATE TABLE owner_sessions (
    session_id    uuid PRIMARY KEY,
    owner_id      uuid NOT NULL,
    token_hash    text NOT NULL UNIQUE,
    remember      boolean NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    last_seen_at  timestamptz NOT NULL DEFAULT now(),
    expires_at    timestamptz NOT NULL,
    revoked_at    timestamptz,
    CONSTRAINT ck_owner_sessions_hash CHECK (token_hash ~ '^sha256:[0-9a-f]{64}$')
)""",
    "CREATE INDEX ix_owner_sessions_owner ON owner_sessions (owner_id) WHERE revoked_at IS NULL",
    """
CREATE TABLE login_attempts (
    attempt_id  uuid PRIMARY KEY,
    client_key  text NOT NULL,
    succeeded   boolean NOT NULL,
    at          timestamptz NOT NULL DEFAULT now()
)""",
    "CREATE INDEX ix_login_attempts_client ON login_attempts (client_key, at DESC)",
]


def upgrade() -> None:
    for statement in _STATEMENTS:
        op.execute(statement)
    ddl.monotonic(op, "owner_credentials", "revision")
    ddl.grant_runtime(op, "owner_credentials", "SELECT", "INSERT", "UPDATE")
    ddl.grant_runtime(op, "owner_sessions", "SELECT", "INSERT", "UPDATE")
    ddl.grant_runtime(op, "login_attempts", "SELECT", "INSERT")
    ddl.grant_retention(op, "owner_sessions", "SELECT", "DELETE")
    ddl.grant_retention(op, "login_attempts", "SELECT", "DELETE")
