"""Долг «ORM против миграций»: таблицы, колонки и обязательность полей в моделях SQLAlchemy совпадают с тем, что создают миграции.
Индексы и имена ограничений проверяет сама схема (миграции — источник правды): модели их не объявляют."""

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

import swarmdeck.core.models  # noqa: F401 — регистрирует все модели в metadata
from swarmdeck.core.models import Base

pytestmark = pytest.mark.pg

_STRUCTURE = {"add_table", "remove_table", "add_column", "remove_column", "modify_nullable"}


async def test_models_and_migrations_agree_on_tables_columns_and_nullability(owner_engine):
    def diff(sync_conn):
        context = MigrationContext.configure(sync_conn, opts={"compare_type": False})
        return compare_metadata(context, Base.metadata)

    async with owner_engine.connect() as conn:
        found = await conn.run_sync(diff)
    flat = [d for item in found for d in (item if isinstance(item, list) else [item])]
    structural = [(d[0], *[getattr(x, "name", x) for x in d[1:4] if not isinstance(x, dict)]) for d in flat if d[0] in _STRUCTURE]
    alembic_only = [s for s in structural if s[1] == "alembic_version"]
    assert [s for s in structural if s not in alembic_only] == []
