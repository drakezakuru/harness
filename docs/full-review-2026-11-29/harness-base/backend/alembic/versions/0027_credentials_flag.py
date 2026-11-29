"""FIND-02 (06): признак «в источнике опубликован ключ» — у доказательства (ключ вырезан сервером до модели и хранения) и у карточки.
Хранится только флаг, значение ключа не хранится нигде (→ п. B6)."""

from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE findings ADD COLUMN credentials_in_post boolean NOT NULL DEFAULT false")
    op.execute("ALTER TABLE evidence ADD COLUMN credentials_redacted boolean NOT NULL DEFAULT false")
