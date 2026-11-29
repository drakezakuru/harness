"""0074: секреты по узлу `roy_node_secrets` + `roy_node_metrics.cpu_count` (a14-servers).

Тело — оригинал агента `migrations/0070_roy_node_secrets.sql` (перенумерован в 0074).
Идемпотентно: CREATE TABLE IF NOT EXISTS / ADD COLUMN IF NOT EXISTS.
"""

from alembic import op

revision = "0074"
down_revision = "0073"
branch_labels = None
depends_on = None

UPGRADE_SQL = r"""
-- Положить в backend/alembic/versions/ как отдельную миграцию (например 0070_roy_node_secrets.py)
-- или применить этот SQL вручную после бэкапа. Файл идемпотентен.

CREATE TABLE IF NOT EXISTS roy_node_secrets (
    secret_id        uuid PRIMARY KEY,
    node_id          uuid NOT NULL REFERENCES roy_nodes(node_id) ON DELETE CASCADE,
    zone             text NOT NULL,
    name             text NOT NULL,
    ciphertext       bytea NOT NULL,
    nonce            bytea NOT NULL,
    key_version      integer NOT NULL CHECK (key_version >= 1),
    crypto_version   text NOT NULL,
    secret_version   bigint NOT NULL CHECK (secret_version >= 1),
    mask             text NOT NULL DEFAULT '',
    revision         bigint NOT NULL DEFAULT 1 CHECK (revision >= 1),
    created_by       uuid,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_roy_node_secrets_node_name UNIQUE (node_id, name),
    CONSTRAINT ck_roy_node_secrets_zone CHECK (zone ~ '^[a-z0-9][a-z0-9_-]{0,31}$'),
    CONSTRAINT ck_roy_node_secrets_name CHECK (name ~ '^[a-z0-9][a-z0-9._-]{0,63}$'),
    CONSTRAINT ck_roy_node_secrets_nonce CHECK (octet_length(nonce) = 12)
);

CREATE INDEX IF NOT EXISTS ix_roy_node_secrets_node_zone
    ON roy_node_secrets (node_id, zone, name);

-- CPU-ядра: в roy_node_metrics их не было; load1/load5 — это загрузка, а не число ядер.
ALTER TABLE roy_node_metrics
    ADD COLUMN IF NOT EXISTS cpu_count integer NOT NULL DEFAULT 0;

-- runtime-роль приложения: без DDL, только строки своих таблиц.
GRANT SELECT, INSERT, UPDATE, DELETE ON roy_node_secrets TO swarmdeck_runtime;
"""

DOWNGRADE_SQL = """
ALTER TABLE roy_node_metrics DROP COLUMN IF EXISTS cpu_count;
DROP TABLE IF EXISTS roy_node_secrets;
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    op.execute(DOWNGRADE_SQL)
