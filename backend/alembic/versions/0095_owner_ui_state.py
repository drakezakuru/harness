"""0095_owner_ui_state: выбранная владельцем сессия — общая для бота и панели.

Revision: 0095
Revises: 0094

Зачем. Шаг 2b: бот умеет выбирать сессию, и этот выбор должен сохраняться
(переживать рестарт) и быть виден в панели. Панель хранит выбор в localStorage,
бот — в памяти; общего места не было.

Почему отдельная таблица, а не колонка в `owner_settings`: у `owner_settings`
есть `revision`, который проверяет PATCH настроек уведомлений
(`expected_revision`). Если бы бот менял выбор сессии в той же строке и двигал
ревизию, параллельное сохранение настроек из панели падало бы с
`stale_revision`.

Откат удаляет только эту таблицу; сессии и сообщения не трогаются.
"""
from alembic import op

revision = "0095"
down_revision = "0094"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE owner_ui_state (
            singleton_id smallint PRIMARY KEY DEFAULT 1,
            current_session_id uuid REFERENCES chat_sessions(id) ON DELETE SET NULL,
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT ck_owner_ui_state_singleton CHECK (singleton_id = 1)
        )
        """
    )
    # runtime-роль ходит под минимальными правами: без гранта таблица «есть», а чтение — permission denied.
    op.execute("GRANT SELECT, INSERT, UPDATE ON owner_ui_state TO swarmdeck_runtime")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS owner_ui_state")
