"""0082: реестр рабочих снимков harness — upload-операции и неизменяемые revisions (A2).

Две таблицы. `harness_upload_operations` — временная операция загрузки (register → staging →
verify → activate по контракту §6); `harness_workspace_revisions` — опубликованный неизменяемый
снимок. Эта миграция только создаёт хранилище: переходы состояний, verify/activate и cleanup —
следующий stage. Ссылка Task на ревизию лежит в `tasks.params.harness_v1.workspace_revision`
(строка `revision_ref`); partial-индекс по этому ключу нужен cleanup-у, который под блокировками
ищет задачи, держащие ревизию.

Откат: таблицы удаляются, но только пустыми — строки реестра означают снимки пользователя, их
удаление необратимо (бэкап и отдельное разрешение — вне этой миграции).
"""

from alembic import op

revision = "0082"
down_revision = "0081"
branch_labels = None
depends_on = None

UPGRADE_SQL = r"""
CREATE TABLE harness_upload_operations (
    upload_id                uuid PRIMARY KEY,
    owner_id                 uuid NOT NULL,
    node_id                  uuid NOT NULL REFERENCES roy_nodes (node_id) ON DELETE RESTRICT,
    command_id               uuid NOT NULL,
    state                    text NOT NULL DEFAULT 'registered',
    revision                 bigint NOT NULL DEFAULT 1,
    staging_id               text NOT NULL,
    staging_locator          text NOT NULL,
    manifest                 bytea NOT NULL,
    manifest_format          text NOT NULL DEFAULT 'manifest-v1',
    manifest_sha256          text NOT NULL,
    files_count              integer NOT NULL,
    total_bytes              bigint NOT NULL,
    generation               bigint NOT NULL DEFAULT 1,
    frozen_generation        bigint,
    frozen_at                timestamptz,
    verified_generation      bigint,
    verified_manifest_sha256 text,
    verified_at              timestamptz,
    published_marker         text,
    published_at             timestamptz,
    workspace_revision_ref   text,
    cleanup_refs             jsonb NOT NULL DEFAULT '{}'::jsonb,
    error_code               text,
    expires_at               timestamptz,
    created_at               timestamptz NOT NULL DEFAULT now(),
    updated_at               timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_harness_upload_owner_command UNIQUE (owner_id, command_id),
    CONSTRAINT uq_harness_upload_staging UNIQUE (staging_id),
    CONSTRAINT ck_harness_upload_state CHECK (state IN
        ('registered', 'staging', 'verifying', 'verified', 'active', 'failed', 'expired')),
    CONSTRAINT ck_harness_upload_revision CHECK (revision >= 1 AND generation >= 1),
    CONSTRAINT ck_harness_upload_staging_id CHECK (staging_id ~ '^stg-[0-9a-f]{32}$'),
    CONSTRAINT ck_harness_upload_format CHECK (manifest_format = 'manifest-v1'),
    CONSTRAINT ck_harness_upload_digest CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT ck_harness_upload_verified_digest CHECK (
        verified_manifest_sha256 IS NULL OR verified_manifest_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT ck_harness_upload_counts CHECK (files_count >= 0 AND total_bytes >= 0),
    CONSTRAINT ck_harness_upload_error CHECK (error_code IS NULL OR error_code ~ '^[a-z0-9_]{1,64}$'),
    CONSTRAINT ck_harness_upload_failed CHECK (state <> 'failed' OR error_code IS NOT NULL),
    CONSTRAINT ck_harness_upload_verified CHECK (
        state NOT IN ('verified', 'active') OR (
            verified_manifest_sha256 = manifest_sha256
            AND verified_generation IS NOT NULL
            AND verified_generation = frozen_generation
            AND verified_at IS NOT NULL)),
    CONSTRAINT ck_harness_upload_active CHECK (
        state <> 'active' OR (
            published_marker IS NOT NULL AND published_at IS NOT NULL
            AND workspace_revision_ref IS NOT NULL)),
    CONSTRAINT ck_harness_upload_ref_only_active CHECK (
        workspace_revision_ref IS NULL OR state = 'active')
);
CREATE INDEX ix_harness_upload_owner_node ON harness_upload_operations (owner_id, node_id, created_at DESC);
CREATE INDEX ix_harness_upload_open ON harness_upload_operations (node_id, state)
    WHERE state IN ('registered', 'staging', 'verifying', 'verified');

CREATE TABLE harness_workspace_revisions (
    revision_id              uuid PRIMARY KEY,
    revision_ref             text NOT NULL,
    owner_id                 uuid NOT NULL,
    node_id                  uuid NOT NULL REFERENCES roy_nodes (node_id) ON DELETE RESTRICT,
    upload_id                uuid NOT NULL REFERENCES harness_upload_operations (upload_id) ON DELETE RESTRICT,
    verified_generation      bigint NOT NULL,
    staging_id               text NOT NULL,
    manifest                 bytea NOT NULL,
    manifest_format          text NOT NULL DEFAULT 'manifest-v1',
    manifest_sha256          text NOT NULL,
    verified_manifest_sha256 text NOT NULL,
    files_count              integer NOT NULL,
    total_bytes              bigint NOT NULL,
    published_marker         text NOT NULL,
    published_at             timestamptz NOT NULL,
    created_at               timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_harness_revision_ref UNIQUE (revision_ref),
    CONSTRAINT uq_harness_revision_upload UNIQUE (upload_id),
    CONSTRAINT ck_harness_revision_ref CHECK (revision_ref ~ '^[A-Za-z0-9._-]{1,128}$'),
    CONSTRAINT ck_harness_revision_generation CHECK (verified_generation >= 1),
    CONSTRAINT ck_harness_revision_format CHECK (manifest_format = 'manifest-v1'),
    CONSTRAINT ck_harness_revision_digest CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT ck_harness_revision_verified CHECK (verified_manifest_sha256 = manifest_sha256),
    CONSTRAINT ck_harness_revision_counts CHECK (files_count >= 0 AND total_bytes >= 0)
);
CREATE INDEX ix_harness_revision_owner_node ON harness_workspace_revisions (owner_id, node_id, created_at DESC);

ALTER TABLE harness_upload_operations
    ADD CONSTRAINT fk_harness_upload_revision_ref
    FOREIGN KEY (workspace_revision_ref) REFERENCES harness_workspace_revisions (revision_ref)
    ON DELETE RESTRICT;

CREATE FUNCTION swarmdeck_harness_upload_guard() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    IF NEW.upload_id IS DISTINCT FROM OLD.upload_id
       OR NEW.owner_id IS DISTINCT FROM OLD.owner_id
       OR NEW.node_id IS DISTINCT FROM OLD.node_id
       OR NEW.command_id IS DISTINCT FROM OLD.command_id
       OR NEW.staging_id IS DISTINCT FROM OLD.staging_id
       OR NEW.staging_locator IS DISTINCT FROM OLD.staging_locator
       OR NEW.manifest IS DISTINCT FROM OLD.manifest
       OR NEW.manifest_format IS DISTINCT FROM OLD.manifest_format
       OR NEW.manifest_sha256 IS DISTINCT FROM OLD.manifest_sha256
       OR NEW.files_count IS DISTINCT FROM OLD.files_count
       OR NEW.total_bytes IS DISTINCT FROM OLD.total_bytes
       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'harness upload identity and manifest are immutable';
    END IF;
    IF NEW.revision < OLD.revision OR NEW.generation < OLD.generation THEN
        RAISE EXCEPTION 'harness upload revision and generation never decrease';
    END IF;
    RETURN NEW;
END
$fn$;
CREATE TRIGGER harness_upload_guard BEFORE UPDATE ON harness_upload_operations
    FOR EACH ROW EXECUTE FUNCTION swarmdeck_harness_upload_guard();

CREATE FUNCTION swarmdeck_harness_revision_guard() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    RAISE EXCEPTION 'harness workspace revisions are immutable';
END
$fn$;
CREATE TRIGGER harness_revision_guard BEFORE UPDATE OR DELETE ON harness_workspace_revisions
    FOR EACH ROW EXECUTE FUNCTION swarmdeck_harness_revision_guard();

CREATE INDEX ix_tasks_harness_workspace_revision
    ON tasks ((params -> 'harness_v1' ->> 'workspace_revision'))
    WHERE (params -> 'harness_v1') IS NOT NULL;

GRANT SELECT, INSERT, UPDATE ON harness_upload_operations TO swarmdeck_runtime;
GRANT SELECT, INSERT ON harness_workspace_revisions TO swarmdeck_runtime;
"""

DOWNGRADE_SQL = r"""
DROP INDEX IF EXISTS ix_tasks_harness_workspace_revision;
DROP TABLE IF EXISTS harness_upload_operations CASCADE;
DROP TABLE IF EXISTS harness_workspace_revisions CASCADE;
DROP FUNCTION IF EXISTS swarmdeck_harness_upload_guard();
DROP FUNCTION IF EXISTS swarmdeck_harness_revision_guard();
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    bind = op.get_bind()
    for table in ("harness_workspace_revisions", "harness_upload_operations"):
        present = bind.exec_driver_sql(f"SELECT EXISTS (SELECT 1 FROM {table})").scalar()
        if present:
            raise RuntimeError(f"{table} содержит строки: откат 0082 удалил бы снимки пользователя")
    op.execute(DOWNGRADE_SQL)
