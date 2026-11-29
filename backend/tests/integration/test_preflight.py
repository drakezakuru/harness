"""Проверка перед стартом: на мигрированной БД — тишина; на пустой — понятное сообщение про миграции (PostgreSQL)."""

import secrets

import pytest
from psycopg import sql
from sqlalchemy.ext.asyncio import async_sessionmaker

from swarmdeck import preflight
from swarmdeck.core.db import make_engine
from swarmdeck.testing.pg import PgDb

pytestmark = pytest.mark.pg


async def test_a_migrated_database_passes_for_the_runtime_role(sessionmaker):
    assert await preflight.missing_tables(sessionmaker) == []
    assert await preflight.check(sessionmaker) is None


async def test_an_empty_database_is_reported_with_the_way_out_and_without_a_stack_trace(pg_admin):
    parts, admin = pg_admin
    name = f"swd_empty_{secrets.token_hex(4)}"
    admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    engine = make_engine(PgDb(name, parts).url)
    try:
        message = await preflight.check(async_sessionmaker(engine, expire_on_commit=False))
    finally:
        await engine.dispose()
        admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
    assert message is not None and "alembic upgrade head" in message and "swarmdeck_runtime" in message and "и ещё" in message


async def test_an_unreachable_database_gets_a_plain_message():
    engine = make_engine("postgresql+asyncpg://nobody:synthetic-pw@127.0.0.1:1/none")
    try:
        message = await preflight.check(async_sessionmaker(engine, expire_on_commit=False))
    finally:
        await engine.dispose()
    assert message is not None and "synthetic-pw" not in message


async def test_a_wrong_password_is_reported_as_unreachable_not_as_missing_tables(pg_admin):
    parts, admin = pg_admin
    role = f"swd_pf_{secrets.token_hex(3)}"
    admin.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD 'synthetic-right'").format(sql.Identifier(role)))
    try:
        host = parts.get("host", "127.0.0.1")
        engine = make_engine(f"postgresql+asyncpg://{role}:synthetic-wrong@/postgres?host={host}")
        try:
            message = await preflight.check(async_sessionmaker(engine, expire_on_commit=False))
        finally:
            await engine.dispose()
    finally:
        admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
    assert message is not None and "недоступна" in message and "synthetic" not in message
