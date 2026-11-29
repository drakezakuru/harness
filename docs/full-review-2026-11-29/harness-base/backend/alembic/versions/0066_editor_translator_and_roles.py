"""Волна 7: таблицы editor_reviews/translation_terms + все роли в ck_tasks_role.

Н-3 ревью 2026-10-17: таблицы editor/translator использовались в коде без миграций.
Колонки — ровно по ORM-моделям (core/models/editor_reviews.py, translation_terms.py).
"""

from alembic import op

revision = "0066"
down_revision = "0065"
branch_labels = None
depends_on = None

_NEW = "('researcher', 'finder', 'browser', 'coder', 'claim', 'verify', 'reviewer', 'recruiter', 'designer', 'integrator', 'qa-runner', 'librarian', 'scout', 'vault-keeper', 'deployer', 'backup-keeper', 'coder-clean', 'harness-keeper', 'roy-master', 'ramzes-keeper', 'sentinel', 'gd-writer', 'gd-sound', 'gd-balancer', 'translator', 'editor', 'channel-analyst', 'fixer', 'key-validator', 'pool-keeper', 'acceptance', 'documentalist', 'contenter')"


def upgrade() -> None:
    op.execute("""
CREATE TABLE IF NOT EXISTS editor_reviews (
    review_id     uuid PRIMARY KEY,
    owner_id      uuid NOT NULL,
    post_id       uuid NOT NULL REFERENCES post_drafts(id) ON DELETE CASCADE,
    post_revision bigint NOT NULL,
    verdict       text NOT NULL,
    issues        jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_at    timestamptz NOT NULL DEFAULT clock_timestamp()
)
""")
    op.execute("CREATE INDEX IF NOT EXISTS ix_editor_reviews_post ON editor_reviews (post_id, created_at DESC)")
    op.execute("GRANT SELECT, INSERT ON editor_reviews TO swarmdeck_runtime")
    op.execute("""
CREATE TABLE IF NOT EXISTS translation_terms (
    term_id    uuid PRIMARY KEY,
    owner_id   uuid NOT NULL,
    src_lang   text NOT NULL,
    dst_lang   text NOT NULL,
    src_term   text NOT NULL,
    dst_term   text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
)
""")
    op.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_translation_terms ON translation_terms (owner_id, src_lang, dst_lang, src_term)")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON translation_terms TO swarmdeck_runtime")
    op.execute("ALTER TABLE tasks DROP CONSTRAINT IF EXISTS ck_tasks_role")
    op.execute(f"ALTER TABLE tasks ADD CONSTRAINT ck_tasks_role CHECK (role IN {_NEW})")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS translation_terms")
    op.execute("DROP TABLE IF EXISTS editor_reviews")
    op.execute("ALTER TABLE tasks DROP CONSTRAINT IF EXISTS ck_tasks_role")
    op.execute("ALTER TABLE tasks ADD CONSTRAINT ck_tasks_role CHECK (role IN "
               "('researcher','finder','browser','coder','claim','verify','reviewer','recruiter','designer'))")
