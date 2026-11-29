"""C16: тип источника `lolz` для разделов форума (расширение ограничения `source_cursors`)."""

from alembic import op

revision = "0048"
down_revision = "0047"
branch_labels = None
depends_on = None

_TYPES = ("web", "telegram", "lolz")


def upgrade() -> None:
    op.execute("ALTER TABLE source_cursors DROP CONSTRAINT ck_source_cursors_type")
    allowed = ", ".join("'" + value + "'" for value in _TYPES)
    op.execute(f"ALTER TABLE source_cursors ADD CONSTRAINT ck_source_cursors_type CHECK (source_type IN ({allowed}))")


def downgrade() -> None:
    op.execute("DELETE FROM source_items WHERE source_ref IN (SELECT source_ref FROM source_cursors WHERE source_type = 'lolz')")
    op.execute("DELETE FROM source_cursors WHERE source_type = 'lolz'")
    op.execute("ALTER TABLE source_cursors DROP CONSTRAINT ck_source_cursors_type")
    allowed = ", ".join("'" + value + "'" for value in ("web", "telegram"))
    op.execute(f"ALTER TABLE source_cursors ADD CONSTRAINT ck_source_cursors_type CHECK (source_type IN ({allowed}))")
