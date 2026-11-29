"""Версия HMAC-ключа отпечатков секретов: отпечаток и чек запроса знают, каким ключом посчитаны (ротация — `python -m swarmdeck.rotate_hmac`)."""

from alembic import op

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE credentials ADD COLUMN hmac_version integer NOT NULL DEFAULT 1")
    op.execute("ALTER TABLE credentials ADD CONSTRAINT ck_credentials_hmac_version CHECK (hmac_version >= 1)")
    op.execute("ALTER TABLE credential_ingestion_receipts ADD COLUMN hmac_version integer NOT NULL DEFAULT 1")
    op.execute(
        "ALTER TABLE credential_ingestion_receipts ADD CONSTRAINT ck_credential_ingestion_receipts_hmac_version CHECK (hmac_version >= 1)"
    )
