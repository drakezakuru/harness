"""0070: retention артефактов — чтение ссылок и DELETE на artifacts для retention.

Положить в backend/alembic/versions/0070_artifacts_retention.py после 0069.
После применения перегенерировать декларации:

    sudo -u postgres .venv/bin/python scripts/generate_grants.py

Проверка: tests/integration/test_grants_declarations.py (сгенерированный
backend/swarmdeck/db/grants/retention.py должен получить колоночные SELECT:
  ("artifact_tasks", "SELECT"): {"artifact_id"},
  ("agent_checkpoints", "SELECT"): {"created_at", "summary_artifact_id", "message_artifact_ids"}
и табличный DELETE на artifacts).

SELECT на artifact_tasks/agent_checkpoints нужен скрипту, чтобы не удалить
артефакт, на который ссылается задача или чекпоинт. agent_checkpoints
намеренно НЕ получает DELETE: таблица append-only (dontdo/guards/append_only.py;
метка в коде — B21, в каноническом ЗАПРЕТЫ.md тот же запрет — B23).
"""

from __future__ import annotations

from alembic import op
from swarmdeck.db import ddl
from swarmdeck.db.roles import RETENTION

revision = "0072"
down_revision = "0071"
branch_labels = None
depends_on = None

# Минимальные колоночные права: retention не читает содержимое ссылающихся
# таблиц, только колонки-ссылки (B1/B2: минимум прав).
COLUMN_SELECTS = (
    ("artifact_tasks", "artifact_id"),
    ("agent_checkpoints", "created_at"),
    ("agent_checkpoints", "summary_artifact_id"),
    ("agent_checkpoints", "message_artifact_ids"),
    ("external_operations", "result_artifact_id"),
    ("journal_entries", "payload_artifact_id"),
    ("outbox_events", "artifact_ids"),
    ("rollback_points", "manifest_artifact_id"),
    ("task_waits", "checkpoint_artifact_id"),
    ("tasks", "artifact_ids"),
    ("tasks", "input_artifact_ids"),
    ("telegram_media_jobs", "artifact_id"),
    ("telegram_reconciliations", "evidence_artifact_id"),
)


def upgrade() -> None:
    for table, column in COLUMN_SELECTS:
        op.execute(f"GRANT SELECT ({column}) ON {table} TO {RETENTION}")
    ddl.grant_retention(op, "artifacts", "DELETE")


def downgrade() -> None:
    op.execute(f"REVOKE DELETE ON artifacts FROM {RETENTION}")
    for table, column in reversed(COLUMN_SELECTS):
        op.execute(f"REVOKE SELECT ({column}) ON {table} FROM {RETENTION}")