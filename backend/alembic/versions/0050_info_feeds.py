"""C19: реестр источников информации (feeds) и их записи. Без DELETE: источник выключают, а не удаляют."""

from alembic import op
from swarmdeck.core.models import feeds  # noqa: F401
from swarmdeck.core.models.base import Base
from swarmdeck.db import ddl

revision = "0050"
down_revision = "0049"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    Base.metadata.tables["info_feeds"].create(bind)
    Base.metadata.tables["feed_items"].create(bind)
    op.execute("ALTER TABLE info_feeds ADD CONSTRAINT ck_info_feeds_platform CHECK (platform IN ('telegram','lolz','web','rss','reddit','x','discord','other'))")
    op.execute("ALTER TABLE info_feeds ADD CONSTRAINT ck_info_feeds_size CHECK (size_class IN ('small','medium','large','unknown'))")
    op.execute("ALTER TABLE info_feeds ADD CONSTRAINT ck_info_feeds_health CHECK (health IN ('ok','blocked','error','unknown','session_missing'))")
    op.execute("ALTER TABLE info_feeds ADD CONSTRAINT ck_info_feeds_language CHECK (language IS NULL OR language ~ '^[a-z]{2}$')")
    op.execute("ALTER TABLE info_feeds ADD CONSTRAINT ck_info_feeds_country CHECK (country IS NULL OR country ~ '^[A-Z]{2}$')")
    op.execute("ALTER TABLE info_feeds ADD CONSTRAINT ck_info_feeds_revision CHECK (revision >= 1)")
    ddl.create_monotonic_function(op)
    ddl.monotonic(op, "info_feeds", "revision")
    ddl.grant_runtime(op, "info_feeds", "SELECT", "INSERT", "UPDATE")
    ddl.grant_runtime(op, "feed_items", "SELECT", "INSERT")
    op.execute("CREATE INDEX ix_feed_items_feed ON feed_items(feed_id, fetched_at DESC)")
    op.execute("CREATE INDEX ix_feed_items_fetched ON feed_items(fetched_at DESC)")


def downgrade() -> None:
    op.execute("DROP TABLE feed_items")
    op.execute("DROP TABLE info_feeds")
