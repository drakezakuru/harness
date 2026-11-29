"""approvals: согласия владельца (C05) — таблица, инварианты и допустимые переходы статуса.

Поля действия неизменны (другая цель, версия, содержимое или срок — новое согласие),
статусы идут только вперёд, одно согласие расходуется одной операцией.
"""

from alembic import op
from swarmdeck.db import ddl

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

_HASH = "'^sha256:[0-9a-f]{64}$'"

_TABLE = f"""
CREATE TABLE owner_approvals (
    approval_id              uuid PRIMARY KEY,
    revision                 bigint NOT NULL DEFAULT 1,
    owner_id                 uuid NOT NULL,
    action_kind              text NOT NULL,
    target_type              text NOT NULL,
    target_id                uuid NOT NULL,
    target_revision          bigint NOT NULL,
    payload_hash             text NOT NULL,
    status                   text NOT NULL,
    expires_at               timestamptz NOT NULL,
    consumed_by_operation_id uuid,
    created_at               timestamptz NOT NULL DEFAULT now(),
    decided_at               timestamptz,
    updated_at               timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_owner_approvals_revision CHECK (revision >= 1 AND target_revision >= 0),
    CONSTRAINT ck_owner_approvals_kind CHECK (action_kind IN
        ('claim', 'verify_run', 'patch_accept', 'deploy', 'secret_export', 'restore_reconcile',
         'restore_resume', 'revert', 'journal_export')),
    CONSTRAINT ck_owner_approvals_target CHECK (target_type = CASE action_kind
        WHEN 'claim' THEN 'offer_revision'
        WHEN 'verify_run' THEN 'verification_request'
        WHEN 'patch_accept' THEN 'patch'
        WHEN 'deploy' THEN 'release'
        WHEN 'secret_export' THEN 'credential'
        WHEN 'restore_reconcile' THEN 'restore'
        WHEN 'restore_resume' THEN 'restore'
        WHEN 'revert' THEN 'rollback_point'
        WHEN 'journal_export' THEN 'session_run' END),
    CONSTRAINT ck_owner_approvals_hash CHECK (payload_hash ~ {_HASH}),
    CONSTRAINT ck_owner_approvals_status CHECK (status IN
        ('pending', 'approved', 'rejected', 'expired', 'revoked', 'consumed')),
    CONSTRAINT ck_owner_approvals_consumed CHECK (
        (status = 'consumed') = (consumed_by_operation_id IS NOT NULL)),
    CONSTRAINT ck_owner_approvals_decided CHECK (
        status NOT IN ('approved', 'rejected', 'consumed') OR decided_at IS NOT NULL)
)"""

_GUARD = """
CREATE FUNCTION swarmdeck_approval_guard() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  IF NEW.approval_id <> OLD.approval_id OR NEW.owner_id <> OLD.owner_id
     OR NEW.action_kind <> OLD.action_kind OR NEW.target_type <> OLD.target_type
     OR NEW.target_id <> OLD.target_id OR NEW.target_revision <> OLD.target_revision
     OR NEW.payload_hash <> OLD.payload_hash OR NEW.expires_at <> OLD.expires_at
     OR NEW.created_at <> OLD.created_at THEN
    RAISE EXCEPTION 'swarmdeck: поля согласия неизменны, нужно новое согласие'
      USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  IF NEW.status <> OLD.status AND NOT (
       (OLD.status = 'pending' AND NEW.status IN ('approved', 'rejected', 'expired', 'revoked'))
       OR (OLD.status = 'approved' AND NEW.status IN ('consumed', 'revoked', 'expired'))) THEN
    RAISE EXCEPTION 'swarmdeck: переход статуса согласия % -> % недопустим', OLD.status, NEW.status
      USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  IF OLD.consumed_by_operation_id IS NOT NULL
     AND NEW.consumed_by_operation_id IS DISTINCT FROM OLD.consumed_by_operation_id THEN
    RAISE EXCEPTION 'swarmdeck: израсходованное согласие нельзя привязать к другой операции'
      USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NEW;
END
$fn$"""


def upgrade() -> None:
    op.execute(_TABLE)
    op.execute(
        "CREATE UNIQUE INDEX ux_owner_approvals_operation ON owner_approvals "
        "(consumed_by_operation_id) WHERE consumed_by_operation_id IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX ix_owner_approvals_open ON owner_approvals (owner_id, expires_at) "
        "WHERE status IN ('pending', 'approved')"
    )
    op.execute(_GUARD)
    op.execute(
        "CREATE TRIGGER owner_approvals_guard BEFORE UPDATE ON owner_approvals "
        "FOR EACH ROW EXECUTE FUNCTION swarmdeck_approval_guard()"
    )
    ddl.monotonic(op, "owner_approvals", "revision")
    ddl.grant_runtime(op, "owner_approvals", "SELECT", "INSERT", "UPDATE")
