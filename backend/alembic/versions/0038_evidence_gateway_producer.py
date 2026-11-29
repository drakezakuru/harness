"""Доказательства итога вызова модели: производители `gateway` (ответ провайдера) и `owner` (заявление владельца о расходе)."""

from alembic import op

revision = "0038"
down_revision = "0037"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE evidence DROP CONSTRAINT ck_evidence_producer")
    op.execute("ALTER TABLE evidence ADD CONSTRAINT ck_evidence_producer CHECK (producer IN ('fetch', 'browser', 'tgreader', 'gateway', 'owner'))")


def downgrade() -> None:
    op.execute("ALTER TABLE evidence DROP CONSTRAINT ck_evidence_producer")
    op.execute("ALTER TABLE evidence ADD CONSTRAINT ck_evidence_producer CHECK (producer IN ('fetch', 'browser', 'tgreader'))")
