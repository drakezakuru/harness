"""AGENT-03: версии промптов (неизменяемые), указатели «текущая версия» и неизменяемые bundle'ы для pin запуска.

Ссылок FOREIGN KEY на `prompt_versions` нет намеренно: таблица append-only (→ п. B23), а TRUNCATE таблицы, на которую
ссылаются, Postgres отклоняет раньше триггера защиты. Целостность ссылок обеспечивает сервис (`services/prompts.py`)."""

from alembic import op
from swarmdeck.db import ddl

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None

_STATEMENTS = [
    """
CREATE TABLE prompt_versions (
    version_id      uuid PRIMARY KEY,
    kind            text NOT NULL,
    name            text NOT NULL,
    version_no      integer NOT NULL,
    content         text NOT NULL,
    content_digest  text NOT NULL,
    author_id       uuid NOT NULL,
    note            text,
    rollback_of     uuid,
    created_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_prompt_versions_kind CHECK (kind IN ('common', 'role', 'subrole')),
    CONSTRAINT ck_prompt_versions_name CHECK (name ~ '^[a-z][a-z0-9:_-]{0,63}$'),
    CONSTRAINT ck_prompt_versions_no CHECK (version_no >= 1),
    CONSTRAINT ck_prompt_versions_size CHECK (char_length(content) BETWEEN 1 AND 65536),
    CONSTRAINT ck_prompt_versions_digest CHECK (content_digest ~ '^sha256:[0-9a-f]{64}$'),
    CONSTRAINT uq_prompt_versions_no UNIQUE (kind, name, version_no)
)""",
    """
CREATE TABLE prompt_pointers (
    pointer_id  uuid PRIMARY KEY,
    kind        text NOT NULL,
    name        text NOT NULL,
    version_id  uuid NOT NULL,
    revision    bigint NOT NULL DEFAULT 1,
    updated_at  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_prompt_pointers UNIQUE (kind, name),
    CONSTRAINT ck_prompt_pointers_revision CHECK (revision >= 1)
)""",
    """
CREATE TABLE prompt_bundles (
    bundle_id          uuid PRIMARY KEY,
    revision           bigint NOT NULL DEFAULT 1,
    common_version_id  uuid NOT NULL,
    role_version_id    uuid NOT NULL,
    subrole_version_id uuid,
    content_digest     text NOT NULL,
    policy_revision    bigint NOT NULL,
    created_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_prompt_bundles_digest CHECK (content_digest ~ '^sha256:[0-9a-f]{64}$'),
    CONSTRAINT ck_prompt_bundles_revision CHECK (revision = 1 AND policy_revision >= 1)
)""",
    "CREATE UNIQUE INDEX ux_prompt_bundles_key ON prompt_bundles (common_version_id, role_version_id, "
    "COALESCE(subrole_version_id, '00000000-0000-0000-0000-000000000000'::uuid), policy_revision)",
]


def upgrade() -> None:
    for statement in _STATEMENTS:
        op.execute(statement)
    ddl.monotonic(op, "prompt_pointers", "revision")
    ddl.append_only(op, "prompt_versions")
    ddl.append_only(op, "prompt_bundles")
    ddl.grant_runtime(op, "prompt_versions", "SELECT", "INSERT")
    ddl.grant_runtime(op, "prompt_pointers", "SELECT", "INSERT", "UPDATE")
    ddl.grant_runtime(op, "prompt_bundles", "SELECT", "INSERT")
