"""Асинхронный доступ к PostgreSQL: engine, сессии, транзакции."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


def make_engine(url: str | URL, *, role: str | None = None, **kwargs: Any) -> AsyncEngine:
    """Engine на asyncpg. `role` — только для тестов: SET ROLE после подключения.

    На сервере runtime подключается собственной логин-ролью, а не повышает/понижает права.
    """
    engine = create_async_engine(url, **kwargs)
    if role is not None:
        quoted = '"' + role.replace('"', '""') + '"'

        @event.listens_for(engine.sync_engine, "connect")
        def _set_role(dbapi_connection: Any, _record: Any) -> None:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute(f"SET ROLE {quoted}")
            finally:
                cursor.close()
            # SET внутри открытой транзакции откатывается вместе с ней (роль слетала бы на rollback)
            dbapi_connection.commit()

    return engine


def make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


_ISOLATION_LEVELS = frozenset({"READ COMMITTED", "REPEATABLE READ", "SERIALIZABLE"})


@asynccontextmanager
async def transaction(
    sessionmaker: async_sessionmaker[AsyncSession], *, isolation_level: str | None = None
) -> AsyncIterator[AsyncSession]:
    """Одна короткая транзакция: commit при успехе, rollback при исключении. Сеть — вне неё."""
    async with sessionmaker() as session:
        async with session.begin():
            if isolation_level is not None:
                if isolation_level not in _ISOLATION_LEVELS:
                    raise ValueError("isolation_level")
                # Первым запросом транзакции: иначе PostgreSQL откажет.
                await session.execute(text(f"SET TRANSACTION ISOLATION LEVEL {isolation_level}"))
            yield session
