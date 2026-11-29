"""Версия ключа шифрования секрета положительна: CHECK `ck_credentials_key_version`.

Ограничение раньше было дописано прямо в уже существовавшую 0008 — базы, прошедшие её без него, его не получили. Теперь оно
добавляется отдельным шагом; `DROP … IF EXISTS` делает шаг безопасным и для баз, где его успела создать правка 0008."""

from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE credentials DROP CONSTRAINT IF EXISTS ck_credentials_key_version")
    op.execute(
        "ALTER TABLE credentials ADD CONSTRAINT ck_credentials_key_version CHECK (key_version IS NULL OR key_version >= 1)"
    )
