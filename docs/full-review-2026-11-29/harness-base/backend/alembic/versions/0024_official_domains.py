"""FIND-03: список официальных доменов сервисов, который ведёт владелец. Только по нему сервер присваивает fetch-доказательству `source_kind=official`."""

from alembic import op
from swarmdeck.db import ddl

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
CREATE TABLE official_domains (
    domain      text PRIMARY KEY,
    created_at  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_official_domains_shape CHECK (
        domain ~ '^(\\*\\.)?([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$' AND char_length(domain) <= 253)
)"""
    )
    ddl.grant_runtime(op, "official_domains", "SELECT", "INSERT", "DELETE")
