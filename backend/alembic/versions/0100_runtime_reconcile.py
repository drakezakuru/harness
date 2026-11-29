"""0100_runtime_reconcile: reconcile swarm_alerts delivery contract across 0097 branches.

Revision ID: 0100
Revises: 0099
"""

from __future__ import annotations

from alembic import op

revision = "0100"
down_revision = "0099"
branch_labels = None
depends_on = None

_EXPECTED_COLUMNS = frozenset({
    "delivery_state",
    "attempt_no",
    "attempt_started_at",
    "next_attempt_at",
    "expires_at",
    "maybe_duplicate",
    "last_error",
})


def upgrade() -> None:
    bind = op.get_bind()
    rows = bind.exec_driver_sql(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = 'swarm_alerts'"
    ).fetchall()
    existing = {r[0] for r in rows}
    present = _EXPECTED_COLUMNS & existing

    if not present:
        op.execute(
            """
            ALTER TABLE public.swarm_alerts
              ADD COLUMN IF NOT EXISTS delivery_state text NOT NULL DEFAULT 'pending'
                CHECK (delivery_state IN ('pending','attempting','delivered','failed')),
              ADD COLUMN IF NOT EXISTS attempt_no integer NOT NULL DEFAULT 0 CHECK (attempt_no >= 0),
              ADD COLUMN IF NOT EXISTS attempt_started_at timestamptz,
              ADD COLUMN IF NOT EXISTS next_attempt_at timestamptz NOT NULL DEFAULT now(),
              ADD COLUMN IF NOT EXISTS expires_at timestamptz NOT NULL DEFAULT (now() + interval '24 hours'),
              ADD COLUMN IF NOT EXISTS maybe_duplicate boolean NOT NULL DEFAULT false,
              ADD COLUMN IF NOT EXISTS last_error text;

            UPDATE public.swarm_alerts
               SET delivery_state = CASE WHEN sent_at IS NOT NULL THEN 'delivered' ELSE 'pending' END,
                   expires_at = created_at + interval '24 hours',
                   next_attempt_at = created_at;

            CREATE INDEX IF NOT EXISTS ix_swarm_alerts_delivery
              ON public.swarm_alerts (next_attempt_at, created_at) WHERE delivery_state='pending';
            """
        )
    elif present == _EXPECTED_COLUMNS:
        idx = bind.exec_driver_sql(
            "SELECT indexdef FROM pg_indexes "
            "WHERE schemaname = 'public' AND tablename = 'swarm_alerts' AND indexname = 'ix_swarm_alerts_delivery'"
        ).scalar()
        if not idx or "delivery_state = 'pending'" not in idx and "delivery_state='pending'" not in idx:
            raise RuntimeError("swarm_alerts has incompatible ix_swarm_alerts_delivery index")
    else:
        missing = sorted(_EXPECTED_COLUMNS - present)
        raise RuntimeError(f"swarm_alerts has partial delivery schema; missing={missing}")


def downgrade() -> None:
    # No-op: 0100 reconciles branched 0097 history to a single contract.
    pass
