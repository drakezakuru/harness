"""C17: артефакты, закрепления, защищённые файлы и история версий."""

from alembic import op
from swarmdeck.db import ddl

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
CREATE TABLE artifacts (
    artifact_id uuid PRIMARY KEY,
    revision bigint NOT NULL DEFAULT 1,
    owner_id uuid NOT NULL,
    created_by uuid NOT NULL,
    task_id uuid,
    content_digest text NOT NULL,
    bytes bigint NOT NULL,
    mime_type text NOT NULL,
    classification text NOT NULL,
    state text NOT NULL,
    derived_from uuid REFERENCES artifacts(artifact_id) ON DELETE RESTRICT,
    storage_key text NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_artifacts_owner_class_digest UNIQUE (owner_id, classification, content_digest),
    CONSTRAINT ck_artifacts_bytes CHECK (bytes >= 0),
    CONSTRAINT ck_artifacts_digest CHECK (content_digest ~ '^sha256:[0-9a-f]{64}$'),
    CONSTRAINT ck_artifacts_classification CHECK (classification IN ('owner_private','model_safe','secret')),
    CONSTRAINT ck_artifacts_state CHECK (state IN ('staged','available','quarantined','deleted')),
    CONSTRAINT ck_artifacts_mime_type CHECK (mime_type IN (
        'application/json','application/octet-stream','application/pdf',
        'image/jpeg','image/png','image/svg+xml','text/html','text/markdown','text/plain'
    ))
)"""
    )
    op.execute("CREATE INDEX ix_artifacts_owner_created ON artifacts (owner_id, created_at)")
    op.execute(
        """
CREATE FUNCTION swarmdeck_artifact_immutable() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    IF (NEW.artifact_id, NEW.revision, NEW.owner_id, NEW.created_by, NEW.task_id,
        NEW.content_digest, NEW.bytes, NEW.mime_type, NEW.classification, NEW.derived_from,
        NEW.storage_key, NEW.created_at)
       IS DISTINCT FROM
       (OLD.artifact_id, OLD.revision, OLD.owner_id, OLD.created_by, OLD.task_id,
        OLD.content_digest, OLD.bytes, OLD.mime_type, OLD.classification, OLD.derived_from,
        OLD.storage_key, OLD.created_at) THEN
        RAISE EXCEPTION 'swarmdeck: artifact content metadata is immutable'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    IF OLD.state = 'staged' AND NEW.state = 'available' THEN
        RETURN NEW;
    END IF;
    IF NEW.state IS DISTINCT FROM OLD.state THEN
        RAISE EXCEPTION 'swarmdeck: invalid artifact state transition'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END
$fn$"""
    )
    op.execute(
        "CREATE TRIGGER artifacts_immutable BEFORE UPDATE ON artifacts "
        "FOR EACH ROW EXECUTE FUNCTION swarmdeck_artifact_immutable()"
    )
    op.execute(
        """
CREATE FUNCTION swarmdeck_artifact_require_staged() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    IF NEW.state <> 'staged' THEN
        RAISE EXCEPTION 'swarmdeck: artifacts must enter through staged state'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END
$fn$"""
    )
    op.execute(
        "CREATE TRIGGER artifacts_staged_insert BEFORE INSERT ON artifacts "
        "FOR EACH ROW EXECUTE FUNCTION swarmdeck_artifact_require_staged()"
    )
    op.execute(
        """
CREATE TABLE artifact_pins (
    pin_id uuid PRIMARY KEY,
    artifact_id uuid NOT NULL REFERENCES artifacts(artifact_id) ON DELETE RESTRICT,
    owner_id uuid NOT NULL,
    kind text NOT NULL,
    ref_id uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_artifact_pins_artifact_kind_ref UNIQUE (artifact_id, kind, ref_id),
    CONSTRAINT ck_artifact_pins_kind CHECK (kind IN (
        'favorite','outbox','operation','active_task','backup','journal','rollback_point'
    ))
)"""
    )
    op.execute("CREATE INDEX ix_artifact_pins_ref ON artifact_pins (kind, ref_id)")
    op.execute(
        """
CREATE TABLE protected_files (
    file_id uuid PRIMARY KEY,
    owner_id uuid NOT NULL,
    root_id uuid NOT NULL,
    relative_name text NOT NULL,
    revision bigint NOT NULL DEFAULT 1,
    content_digest text NOT NULL,
    bytes bigint NOT NULL,
    classification text NOT NULL,
    allowed_actions text[] NOT NULL DEFAULT '{}',
    current_artifact_id uuid NOT NULL REFERENCES artifacts(artifact_id) ON DELETE RESTRICT,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_protected_files_owner_path UNIQUE (owner_id, root_id, relative_name),
    CONSTRAINT ck_protected_files_revision CHECK (revision >= 1),
    CONSTRAINT ck_protected_files_bytes CHECK (bytes >= 0),
    CONSTRAINT ck_protected_files_digest CHECK (content_digest ~ '^sha256:[0-9a-f]{64}$'),
    CONSTRAINT ck_protected_files_classification CHECK (classification IN ('owner_private','model_safe','secret'))
)"""
    )
    op.execute("CREATE INDEX ix_protected_files_owner_root ON protected_files (owner_id, root_id)")
    op.execute(
        """
CREATE TABLE file_versions (
    file_id uuid NOT NULL REFERENCES protected_files(file_id) ON DELETE RESTRICT,
    revision bigint NOT NULL,
    artifact_id uuid NOT NULL REFERENCES artifacts(artifact_id) ON DELETE RESTRICT,
    content_digest text NOT NULL,
    bytes bigint NOT NULL,
    classification text NOT NULL,
    saved_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (file_id, revision),
    CONSTRAINT ck_file_versions_revision CHECK (revision >= 1),
    CONSTRAINT ck_file_versions_bytes CHECK (bytes >= 0)
)"""
    )
    op.execute(
        """
CREATE TABLE file_write_intents (
    intent_id uuid PRIMARY KEY,
    file_id uuid NOT NULL REFERENCES protected_files(file_id) ON DELETE RESTRICT,
    expected_revision bigint NOT NULL,
    expected_digest text NOT NULL,
    target_revision bigint NOT NULL,
    content_artifact_id uuid NOT NULL REFERENCES artifacts(artifact_id) ON DELETE RESTRICT,
    target_digest text NOT NULL,
    target_bytes bigint NOT NULL,
    staging_name text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_file_write_intents_file_id UNIQUE (file_id),
    CONSTRAINT ck_file_write_intents_expected_revision CHECK (expected_revision >= 1),
    CONSTRAINT ck_file_write_intents_target_revision CHECK (target_revision = expected_revision + 1),
    CONSTRAINT ck_file_write_intents_bytes CHECK (target_bytes >= 0)
)"""
    )

    ddl.grant_runtime(op, "artifacts", "SELECT", "INSERT")
    op.execute("GRANT UPDATE (state) ON artifacts TO swarmdeck_runtime")
    op.execute("REVOKE DELETE ON artifacts FROM swarmdeck_runtime")
    ddl.grant_runtime(op, "artifact_pins", "SELECT", "INSERT", "DELETE")
    ddl.grant_runtime(op, "protected_files", "SELECT", "INSERT")
    op.execute(
        "GRANT UPDATE (revision, content_digest, bytes, current_artifact_id, updated_at) "
        "ON protected_files TO swarmdeck_runtime"
    )
    ddl.grant_runtime(op, "file_versions", "SELECT", "INSERT")
    ddl.grant_runtime(op, "file_write_intents", "SELECT", "INSERT", "DELETE")
    op.execute(
        "GRANT SELECT ON artifacts, artifact_pins, protected_files, file_versions, file_write_intents "
        "TO swarmdeck_backup"
    )
    ddl.grant_retention(
        op, "artifacts", "SELECT"
    )
    ddl.grant_retention(
        op, "artifact_pins", "SELECT"
    )
    ddl.grant_retention(
        op, "protected_files", "SELECT"
    )
    ddl.grant_retention(
        op, "file_versions", "SELECT"
    )
    ddl.grant_retention(
        op, "file_write_intents", "SELECT"
    )
