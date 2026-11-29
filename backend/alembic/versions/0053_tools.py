"""Реестр инструментов агентов: ключи API (поиск, веб-агент, соцсети) как управляемые из панели инструменты."""

from alembic import op
from swarmdeck.core.models import tools  # noqa: F401
from swarmdeck.core.models.base import Base
from swarmdeck.db import ddl

revision = "0053"
down_revision = "0052"
branch_labels = None
depends_on = None

_KINDS = (
    "llm", "search", "fetch", "browser_action", "registration", "credential_check", "model_verification", "proxy",
    "patch_accept", "deployment", "restore", "host_control", "media_generation", "tool_call",
)


def _set_kinds(kinds: tuple[str, ...]) -> None:
    op.execute("ALTER TABLE external_operations DROP CONSTRAINT ck_external_operations_kind")
    quoted = ",".join(f"'{k}'" for k in kinds)
    op.execute(f"ALTER TABLE external_operations ADD CONSTRAINT ck_external_operations_kind CHECK (kind IN ({quoted}))")


def upgrade() -> None:
    bind = op.get_bind()
    for name in ("tool_defs", "tool_role_allow", "tool_settings"):
        Base.metadata.tables[name].create(bind)
    op.execute("INSERT INTO tool_settings (singleton_id) VALUES (1)")
    for table in ("tool_defs", "tool_settings"):
        ddl.monotonic(op, table, "revision")
    ddl.grant_runtime(op, "tool_defs", "SELECT", "INSERT", "UPDATE")
    ddl.grant_runtime(op, "tool_role_allow", "SELECT", "INSERT", "DELETE")
    ddl.grant_runtime(op, "tool_settings", "SELECT", "UPDATE")
    _set_kinds(_KINDS)


def downgrade() -> None:
    _set_kinds(tuple(k for k in _KINDS if k != "tool_call"))
    op.execute("DROP TABLE tool_settings")
    op.execute("DROP TABLE tool_role_allow")
    op.execute("DROP TABLE tool_defs")
