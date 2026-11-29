"""Gateway: модели источника — пределы выхода, платность и подтверждённая бесплатность (→ B32, B33)."""

from alembic import op
from swarmdeck.db import ddl

revision = "0011"
down_revision = "0008"
branch_labels = None
depends_on = None

_STATEMENTS = [
    """
CREATE TABLE source_models (
    source_id uuid NOT NULL REFERENCES sources (source_id),
    alias text NOT NULL,
    upstream_model text NOT NULL,
    max_output_cap integer NOT NULL,
    default_max_output integer NOT NULL,
    enforces_max_tokens boolean NOT NULL DEFAULT true,
    paid boolean NOT NULL DEFAULT true,
    free_confirmed boolean NOT NULL DEFAULT false,
    fixed_fee_usd numeric(24,12) NOT NULL DEFAULT 0,
    context_limit integer,
    enabled boolean NOT NULL DEFAULT true,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source_id, alias),
    CONSTRAINT ck_source_models_alias CHECK (alias ~ '^[A-Za-z0-9][A-Za-z0-9._:/+-]{0,127}$'),
    CONSTRAINT ck_source_models_upstream CHECK (char_length(upstream_model) BETWEEN 1 AND 200),
    CONSTRAINT ck_source_models_output CHECK
        (max_output_cap > 0 AND default_max_output > 0 AND default_max_output <= max_output_cap),
    CONSTRAINT ck_source_models_fee CHECK (fixed_fee_usd >= 0),
    CONSTRAINT ck_source_models_context CHECK (context_limit IS NULL OR context_limit > 0),
    CONSTRAINT ck_source_models_free CHECK (NOT (paid AND free_confirmed))
)""",
]


def upgrade() -> None:
    for statement in _STATEMENTS:
        op.execute(statement)
    ddl.grant_runtime(op, "source_models", "SELECT", "INSERT", "UPDATE")
