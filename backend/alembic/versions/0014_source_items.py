"""FIND-02: курсоры источников и принятые элементы (посты, строки списков): идемпотентный приём, пауза FloodWait, статус сессии."""

from alembic import op
from swarmdeck.db import ddl

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None

_STATEMENTS = [
    """
CREATE TABLE source_cursors (
    source_ref   text PRIMARY KEY,
    source_type  text NOT NULL,
    cursor       text,
    status       text NOT NULL DEFAULT 'active',
    not_before   timestamptz,
    revision     bigint NOT NULL DEFAULT 1,
    updated_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_source_cursors_ref CHECK (source_ref ~ '^[a-z0-9][a-z0-9:._/-]{0,255}$'),
    CONSTRAINT ck_source_cursors_type CHECK (source_type IN ('web', 'telegram')),
    CONSTRAINT ck_source_cursors_status CHECK (status IN ('active', 'session_missing', 'session_revoked', 'disabled')),
    CONSTRAINT ck_source_cursors_revision CHECK (revision >= 1)
)""",
    """
CREATE TABLE source_items (
    item_id         uuid PRIMARY KEY,
    source_ref      text NOT NULL REFERENCES source_cursors (source_ref),
    remote_item_id  text,
    content_hash    text NOT NULL,
    published_at    timestamptz,
    fetched_at      timestamptz NOT NULL,
    artifact_id     uuid REFERENCES artifacts (artifact_id),
    parse_version   integer NOT NULL DEFAULT 1,
    revision        bigint NOT NULL DEFAULT 1,
    first_seen_at   timestamptz NOT NULL DEFAULT now(),
    last_changed_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_source_items_hash CHECK (content_hash ~ '^sha256:[0-9a-f]{64}$'),
    CONSTRAINT ck_source_items_revision CHECK (revision >= 1)
)""",
    # элемент идентифицируется удалённым id (пост); без id — только содержимым: тот же текст не принимается дважды
    "CREATE UNIQUE INDEX ux_source_items_remote ON source_items (source_ref, remote_item_id) WHERE remote_item_id IS NOT NULL",
    "CREATE UNIQUE INDEX ux_source_items_hash ON source_items (source_ref, content_hash) WHERE remote_item_id IS NULL",
]


def upgrade() -> None:
    for statement in _STATEMENTS:
        op.execute(statement)
    ddl.monotonic(op, "source_cursors", "revision")
    ddl.monotonic(op, "source_items", "revision")
    ddl.grant_runtime(op, "source_cursors", "SELECT", "INSERT", "UPDATE")
    ddl.grant_runtime(op, "source_items", "SELECT", "INSERT", "UPDATE")
    ddl.grant_retention(op, "source_items", "SELECT", "DELETE")
