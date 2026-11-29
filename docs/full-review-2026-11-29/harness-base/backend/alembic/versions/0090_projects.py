"""0090_projects: проекты-папки, настройки проекта, chat_sessions.project_id.

Revision: 0090
Revises: 0089

Старые сессии остаются с project_id NULL («Без проекта»). Откат удаляет новые
таблицы и колонку; данные сессий не затрагиваются.
"""
from alembic import op

revision = "0090"
down_revision = "0089"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE TABLE projects ("
        "id uuid PRIMARY KEY, name text NOT NULL CHECK (length(name) BETWEEN 1 AND 120), "
        "author_id uuid NOT NULL, archived_at timestamptz, created_at timestamptz NOT NULL DEFAULT now())"
    )
    op.execute("CREATE INDEX ix_projects_author ON projects (author_id, created_at DESC)")
    op.execute(
        "CREATE TABLE project_settings ("
        "project_id uuid PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE, "
        "mask_enabled boolean NOT NULL DEFAULT false, mask_patterns jsonb NOT NULL DEFAULT '[]'::jsonb, "
        "workdir text, default_model text, updated_by uuid, updated_at timestamptz NOT NULL DEFAULT now())"
    )
    op.execute("ALTER TABLE chat_sessions ADD COLUMN project_id uuid REFERENCES projects(id) ON DELETE SET NULL")
    op.execute("CREATE INDEX ix_chat_sessions_project ON chat_sessions (project_id) WHERE project_id IS NOT NULL")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON projects TO swarmdeck_runtime")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON project_settings TO swarmdeck_runtime")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_chat_sessions_project")
    op.execute("ALTER TABLE chat_sessions DROP COLUMN IF EXISTS project_id")
    op.execute("DROP TABLE IF EXISTS project_settings")
    op.execute("DROP TABLE IF EXISTS projects")
