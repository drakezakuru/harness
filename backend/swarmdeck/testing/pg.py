"""Плагин pytest: PostgreSQL для тестов. Подключается через addopts `-p swarmdeck.testing.pg`.

Схема: один раз за сессию — шаблонная БД с миграциями от роли schema_migrator; на каждый тест —
чистая копия (`CREATE DATABASE ... TEMPLATE`). Параллельные сессии не пересекаются (уникальные имена).
Нет сервера — тесты `skipped` с причиной; SWARMDECK_REQUIRE_PG=1 превращает это в ошибку.
"""

from __future__ import annotations

import getpass
import os
import secrets
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import psycopg
import pytest
import pytest_asyncio
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from swarmdeck.core.db import make_engine, make_sessionmaker
from swarmdeck.db.roles import MIGRATOR, RUNTIME, ensure_roles_sql

BACKEND_DIR = Path(__file__).resolve().parents[2]
STALE_AFTER_SECONDS = 3 * 3600
_PREFIX = "swd_"


def _admin_dsn() -> str:
    return os.environ.get("SWARMDECK_TEST_PG_ADMIN_DSN") or (
        f"postgresql://{getpass.getuser()}@/postgres?host=/var/run/postgresql"
    )


def _parts(dsn: str) -> dict[str, str]:
    return {k: str(v) for k, v in conninfo_to_dict(dsn).items()}


def _libpq_url(parts: dict[str, str], dbname: str) -> str:
    user = quote(parts.get("user", ""), safe="")
    password = f":{quote(parts['password'], safe='')}" if parts.get("password") else ""
    host = parts.get("host", "")
    db = quote(dbname, safe="")
    if host.startswith("/"):
        # Порт нестандартного кластера задаётся и для unix-сокета, иначе libpq ищет 5432.
        port = f"&port={parts['port']}" if parts.get("port") else ""
        return f"postgresql://{user}{password}@/{db}?host={quote(host, safe='/')}{port}"
    port = f":{parts['port']}" if parts.get("port") else ""
    return f"postgresql://{user}{password}@{host}{port}/{db}"


def _async_url(parts: dict[str, str], dbname: str) -> URL:
    return URL.create(
        "postgresql+asyncpg",
        username=parts.get("user"),
        password=parts.get("password"),
        host=parts.get("host"),
        port=int(parts["port"]) if parts.get("port") else None,
        database=dbname,
    )


@dataclass(frozen=True)
class PgDb:
    name: str
    parts: dict[str, str]

    @property
    def sync_conninfo(self) -> str:
        return _libpq_url(self.parts, self.name)

    @property
    def url(self) -> URL:
        return _async_url(self.parts, self.name)

    def engine(self, *, role: str | None = None) -> AsyncEngine:
        return make_engine(self.url, role=role)


def _skip_or_fail(reason: str) -> None:
    if os.environ.get("SWARMDECK_REQUIRE_PG") == "1":
        pytest.fail(reason, pytrace=False)
    pytest.skip(reason)


def _drop(conn: psycopg.Connection, name: str) -> None:
    conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _drop_stale(conn: psycopg.Connection) -> None:
    now = time.time()
    rows = conn.execute(
        "SELECT datname FROM pg_database WHERE datname LIKE %s", (_PREFIX.replace("_", r"\_") + "%",)
    ).fetchall()
    for (name,) in rows:
        pieces = name.split("_")
        if len(pieces) >= 3 and pieces[2].isdigit() and now - int(pieces[2]) > STALE_AFTER_SECONDS:
            _drop(conn, name)


@pytest.fixture(scope="session")
def pg_admin() -> Iterator[tuple[dict[str, str], psycopg.Connection]]:
    parts = _parts(_admin_dsn())
    try:
        conn = psycopg.connect(_libpq_url(parts, "postgres"), autocommit=True, connect_timeout=5)
    except psycopg.Error as exc:
        _skip_or_fail(
            f"PostgreSQL недоступен ({type(exc).__name__}); запустите scripts/pg_test_cluster.sh"
        )
        raise
    try:
        _drop_stale(conn)
        conn.execute(ensure_roles_sql())
        yield parts, conn
    finally:
        conn.close()


@pytest.fixture(scope="session")
def pg_template(pg_admin: tuple[dict[str, str], psycopg.Connection]) -> Iterator[PgDb]:
    parts, admin = pg_admin
    name = f"{_PREFIX}tpl_{int(time.time())}_{os.getpid()}_{secrets.token_hex(3)}"
    admin.execute(f'CREATE DATABASE "{name}"')
    template = PgDb(name, parts)
    try:
        with psycopg.connect(template.sync_conninfo, autocommit=True) as conn:
            conn.execute(f"GRANT CREATE ON SCHEMA public TO {MIGRATOR}")
        env = {**os.environ, "SWARMDECK_MIGRATION_DSN": template.sync_conninfo}
        proc = subprocess.run(
            [sys.executable, "-m", "alembic", "-c", str(BACKEND_DIR / "alembic.ini"),
             "-x", f"role={MIGRATOR}", "upgrade", "heads"],
            cwd=BACKEND_DIR, env=env, capture_output=True, text=True, check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"alembic upgrade не прошёл:\n{proc.stderr[-3000:]}")
        yield template
    finally:
        _drop(admin, name)


@pytest.fixture
def pg_db(
    pg_admin: tuple[dict[str, str], psycopg.Connection], pg_template: PgDb
) -> Iterator[PgDb]:
    parts, admin = pg_admin
    name = f"{_PREFIX}t_{int(time.time())}_{os.getpid()}_{secrets.token_hex(4)}"
    admin.execute(f'CREATE DATABASE "{name}" TEMPLATE "{pg_template.name}"')
    try:
        yield PgDb(name, parts)
    finally:
        _drop(admin, name)


@pytest_asyncio.fixture
async def owner_engine(pg_db: PgDb) -> AsyncIterator[AsyncEngine]:
    """Суперпользователь: подготовка данных в обход прав runtime (только в тестах)."""
    engine = pg_db.engine()
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def engine(pg_db: PgDb) -> AsyncIterator[AsyncEngine]:
    """Engine под ролью runtime — как в проде: минимальные права, без DDL."""
    engine = pg_db.engine(role=RUNTIME)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
def sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return make_sessionmaker(engine)


@pytest.fixture
def owner_sessionmaker(owner_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return make_sessionmaker(owner_engine)
