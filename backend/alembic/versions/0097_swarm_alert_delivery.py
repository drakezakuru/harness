"""0097_swarm_alert_delivery: durable-обязательства доставки тревог роя (L9-HERMES-DELIVERY).

Revision: 0097
Revises: 0096

Зачем. Тревоги `swarm_alerts` уходили в Telegram «отправил — пометил»: сбой отправки
глотался логом, число попыток не ограничивалось, падение между отправкой и пометкой
давало немаркированный дубль, а исчерпание/устаревание не были видны владельцу.

Мягкая миграция: только новые колонки со значениями по умолчанию. Старые строки
читаются как раньше: `sent_at` остаётся, отправленные помечаются `delivered`,
неотправленные получают обязательство с сроком от момента создания. Откат снимает
только эти колонки; текст и факт отправки не затрагиваются.
"""
from alembic import op

revision = "0097"
down_revision = "0096"
branch_labels = None
depends_on = None

_COLUMNS = (
    "delivery_state", "attempt_no", "attempt_started_at", "next_attempt_at",
    "expires_at", "maybe_duplicate", "last_error",
)


def upgrade() -> None:
    op.execute(
        "ALTER TABLE swarm_alerts "
        "ADD COLUMN delivery_state text NOT NULL DEFAULT 'pending' "
        "CHECK (delivery_state IN ('pending','attempting','delivered','failed')), "
        "ADD COLUMN attempt_no integer NOT NULL DEFAULT 0 CHECK (attempt_no >= 0), "
        "ADD COLUMN attempt_started_at timestamptz, "
        "ADD COLUMN next_attempt_at timestamptz NOT NULL DEFAULT now(), "
        "ADD COLUMN expires_at timestamptz NOT NULL DEFAULT (now() + interval '24 hours'), "
        "ADD COLUMN maybe_duplicate boolean NOT NULL DEFAULT false, "
        "ADD COLUMN last_error text"
    )
    op.execute(
        "UPDATE swarm_alerts SET "
        "delivery_state = CASE WHEN sent_at IS NOT NULL THEN 'delivered' ELSE 'pending' END, "
        "expires_at = created_at + interval '24 hours', "
        "next_attempt_at = created_at"
    )
    op.execute(
        "CREATE INDEX ix_swarm_alerts_delivery ON swarm_alerts (next_attempt_at, created_at) "
        "WHERE delivery_state = 'pending'"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_swarm_alerts_delivery")
    for column in reversed(_COLUMNS):
        op.execute(f"ALTER TABLE swarm_alerts DROP COLUMN IF EXISTS {column}")