"""Окружение Alembic. DSN — `-x dsn=...` или SWARMDECK_MIGRATION_DSN; роль — `-x role=...`.

Миграции идут от `schema_migrator` (владелец таблиц), runtime их не запускает и DDL не имеет.
"""

from __future__ import annotations

import os

from sqlalchemy import create_engine, pool, text

from alembic import context
from swarmdeck.core.models import Base
from swarmdeck.db.autogenerate import comparer_opts

config = context.config
target_metadata = Base.metadata


def _settings() -> tuple[str, str | None]:
    args = context.get_x_argument(as_dictionary=True)
    dsn = args.get("dsn") or os.environ.get("SWARMDECK_MIGRATION_DSN")
    if not dsn:
        raise RuntimeError("Нужен DSN миграций: -x dsn=... или SWARMDECK_MIGRATION_DSN")
    if dsn.startswith("postgresql://"):
        dsn = "postgresql+psycopg://" + dsn.removeprefix("postgresql://")
    role = args.get("role") or os.environ.get("SWARMDECK_MIGRATOR_ROLE")
    return dsn, role


def run_migrations_online() -> None:
    dsn, role = _settings()
    engine = create_engine(dsn, poolclass=pool.NullPool)
    with engine.connect() as connection:
        if role:
            quoted = '"' + role.replace('"', '""') + '"'
            connection.execute(text(f"SET ROLE {quoted}"))
            connection.commit()
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            **comparer_opts(connection),
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    raise RuntimeError("Офлайн-режим миграций не поддерживается: DDL содержит триггеры и права")
run_migrations_online()
