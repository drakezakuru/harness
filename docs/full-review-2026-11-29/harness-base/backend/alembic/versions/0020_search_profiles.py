"""FIND-01/ORCH-09: профили суточного обхода (SearchProfile). Расписание профиля живёт в планировщике (job `source_sweep`)."""

from alembic import op
from swarmdeck.db import ddl

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
CREATE TABLE search_profiles (
    profile_id   uuid PRIMARY KEY,
    revision     bigint NOT NULL DEFAULT 1,
    name         text NOT NULL,
    categories   text[] NOT NULL,
    languages    text[] NOT NULL DEFAULT '{}',
    source_refs  text[] NOT NULL DEFAULT '{}',
    filters      jsonb NOT NULL DEFAULT '{}',
    free_text    text,
    schedule     jsonb,
    enabled      boolean NOT NULL DEFAULT true,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_search_profiles_revision CHECK (revision >= 1),
    CONSTRAINT ck_search_profiles_categories CHECK (
        cardinality(categories) >= 1 AND categories <@ ARRAY['llm', 'hosting', 'proxy', 'other']),
    CONSTRAINT ck_search_profiles_name CHECK (char_length(name) BETWEEN 1 AND 512)
)"""
    )
    ddl.monotonic(op, "search_profiles", "revision")
    ddl.grant_runtime(op, "search_profiles", "SELECT", "INSERT", "UPDATE")
