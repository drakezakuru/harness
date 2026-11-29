"""Telegram registry, durable editorial workflow and broker leases; additive."""

from alembic import op
from swarmdeck.core.models import telegram  # noqa: F401
from swarmdeck.core.models.base import Base
from swarmdeck.db import ddl
from swarmdeck.db.roles import RUNTIME
from swarmdeck.wire.c05_approval import TARGET_TYPES

revision = "0040"
down_revision = "0039"
branch_labels = None
depends_on = None

_TABLES = (
    "telegram_registry",
    "telegram_assignments",
    "telegram_broker_leases",
    "telegram_drafts",
    "telegram_draft_versions",
    "telegram_reviews",
    "telegram_effects",
    "telegram_messages",
    "telegram_media_jobs",
    "telegram_chat_context",
)


def upgrade() -> None:
    for name in _TABLES:
        Base.metadata.tables[name].create(op.get_bind())
        ddl.grant_runtime(op, name, "SELECT", "INSERT", "UPDATE")
    for name in ("telegram_draft_versions", "telegram_reviews"):
        op.execute(f"REVOKE UPDATE ON {name} FROM {RUNTIME}")
        ddl.append_only(op, name)
    op.execute(
        "CREATE UNIQUE INDEX ux_telegram_bot_credential ON telegram_registry(credential_id) WHERE kind = 'bot' AND credential_id IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX ux_telegram_entity_remote ON telegram_registry(owner_id, kind, remote_id, parent_id) WHERE remote_id IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX ix_telegram_effect_due ON telegram_effects(scheduled_at) WHERE state = 'queued'"
    )
    op.execute(
        "ALTER TABLE telegram_registry ADD CONSTRAINT ck_telegram_registry_kind CHECK (kind IN ('account','bot','entity','topic','source'))"
    )
    op.execute(
        "ALTER TABLE telegram_effects ADD CONSTRAINT ck_telegram_effect_state CHECK (state IN ('preview','queued','dispatched','sent','unknown','cancelled','failed'))"
    )
    from swarmdeck.wire.enums import OperationKind
    op.execute("ALTER TABLE external_operations DROP CONSTRAINT ck_external_operations_kind")
    operation_kinds = ",".join("'" + kind.value + "'" for kind in OperationKind)
    op.execute(f"ALTER TABLE external_operations ADD CONSTRAINT ck_external_operations_kind CHECK (kind IN ({operation_kinds}))")
    op.execute("ALTER TABLE owner_approvals DROP CONSTRAINT ck_owner_approvals_kind")
    op.execute("ALTER TABLE owner_approvals DROP CONSTRAINT ck_owner_approvals_target")
    kinds = ",".join("'" + k.value + "'" for k in TARGET_TYPES)
    cases = " ".join("WHEN '" + k.value + "' THEN '" + v + "'" for k, v in TARGET_TYPES.items())
    op.execute(
        f"ALTER TABLE owner_approvals ADD CONSTRAINT ck_owner_approvals_kind CHECK (action_kind IN ({kinds}))"
    )
    op.execute(
        f"ALTER TABLE owner_approvals ADD CONSTRAINT ck_owner_approvals_target CHECK (target_type = CASE action_kind {cases} END)"
    )
    op.execute(
        "INSERT INTO stop_participants(name, required, configured) VALUES ('telegram_broker', false, false)"
    )


def downgrade() -> None:
    raise RuntimeError("0040 retains editorial history; use an owner-reviewed restore")
