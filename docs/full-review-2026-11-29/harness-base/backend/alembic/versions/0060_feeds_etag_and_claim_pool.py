"""0060: ETag/Last-Modified источников в БД, пул прокси, пул расходников и расширение claim_attempts."""

from alembic import op
from swarmdeck.core.models import claims, feeds, royal  # noqa: F401
from swarmdeck.core.models.base import Base
from swarmdeck.db import ddl

revision = "0060"
down_revision = "0059"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE info_feeds ADD COLUMN IF NOT EXISTS etag TEXT")
    op.execute("ALTER TABLE info_feeds ADD COLUMN IF NOT EXISTS last_modified TEXT")
    op.execute("ALTER TABLE claim_attempts ADD COLUMN IF NOT EXISTS task_id UUID")
    op.execute("ALTER TABLE claim_attempts ADD COLUMN IF NOT EXISTS proxy_id UUID")
    op.execute("ALTER TABLE claim_attempts ADD COLUMN IF NOT EXISTS consumable_id UUID")
    op.execute("ALTER TABLE claim_attempts ADD COLUMN IF NOT EXISTS note TEXT")
    Base.metadata.tables["proxy_pool"].create(op.get_bind())
    Base.metadata.tables["claim_consumables"].create(op.get_bind())
    op.execute("ALTER TABLE proxy_pool ADD CONSTRAINT ck_proxy_protocol CHECK (protocol IN ('http','https','socks5'))")
    op.execute("ALTER TABLE proxy_pool ADD CONSTRAINT ck_proxy_health CHECK (health IN ('unknown','ok','dead'))")
    op.execute("ALTER TABLE claim_consumables ADD CONSTRAINT ck_consumable_kind CHECK (kind IN ('email','card','phone','account'))")
    op.execute("ALTER TABLE claim_consumables ADD CONSTRAINT ck_consumable_status CHECK (status IN ('ready','used','exhausted','disabled'))")
    ddl.grant_runtime(op, "proxy_pool", "SELECT", "INSERT", "UPDATE")
    ddl.grant_runtime(op, "claim_consumables", "SELECT", "INSERT", "UPDATE")


def downgrade() -> None:
    op.execute("DROP TABLE claim_consumables")
    op.execute("DROP TABLE proxy_pool")
    op.execute("ALTER TABLE claim_attempts DROP COLUMN note")
    op.execute("ALTER TABLE claim_attempts DROP COLUMN consumable_id")
    op.execute("ALTER TABLE claim_attempts DROP COLUMN proxy_id")
    op.execute("ALTER TABLE claim_attempts DROP COLUMN task_id")
    op.execute("ALTER TABLE info_feeds DROP COLUMN last_modified")
    op.execute("ALTER TABLE info_feeds DROP COLUMN etag")
