"""0081: состояние `needs_check` для попыток claim.

Зачем. `sync_claims` раньше ставил `succeeded` по факту завершения задачи, а не по
факту получения оффера: агент возвращал `partial` с отказом, задача закрывалась `done`,
и владелец видел «забрано» там, где ничего не получено (2026-10-21: 21 ложная запись
из 40). Теперь статус выводится из результата, и нужно честное состояние для случая
«задача выполнена, но ключ не сохранён» — это `needs_check`, а не успех и не провал.

Миграция только расширяет допустимый список: существующие значения не меняются,
откат удаляет `needs_check` (строк с ним при откате быть не должно — проверка в downgrade).
"""

from alembic import op

revision = "0081"
down_revision = "0080"
branch_labels = None
depends_on = None

STATES_OLD = (
    "'planned', 'waiting_owner', 'submitted', 'unknown', "
    "'succeeded', 'failed', 'refused', 'skipped'"
)
STATES_NEW = (
    "'planned', 'waiting_owner', 'submitted', 'unknown', "
    "'succeeded', 'failed', 'refused', 'skipped', 'needs_check'"
)


def upgrade() -> None:
    op.execute("ALTER TABLE claim_attempts DROP CONSTRAINT IF EXISTS claim_attempts_state_check")
    op.execute("ALTER TABLE claim_attempts DROP CONSTRAINT IF EXISTS state")
    op.execute(
        "ALTER TABLE claim_attempts ADD CONSTRAINT claim_attempts_state_check "
        f"CHECK (state = ANY (ARRAY[{STATES_NEW}]::text[]))"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE claim_attempts SET state = 'unknown' WHERE state = 'needs_check'"
    )
    op.execute("ALTER TABLE claim_attempts DROP CONSTRAINT IF EXISTS claim_attempts_state_check")
    op.execute(
        "ALTER TABLE claim_attempts ADD CONSTRAINT claim_attempts_state_check "
        f"CHECK (state = ANY (ARRAY[{STATES_OLD}]::text[]))"
    )
