"""Миграции 0089–0093: подъём и откат на отдельной БД; откат непустых таблиц допустим только по документированным правилам.

Каждый тест поднимает и откатывает своё звено цепочки, а не «последнюю миграцию»: номера головы
здесь не фиксируются, поэтому добавление следующей миграции тесты не ломает.
"""

from __future__ import annotations

import os
import secrets
import subprocess
import sys
import time

import psycopg
import pytest

from swarmdeck.db.roles import MIGRATOR
from swarmdeck.testing.pg import _PREFIX, BACKEND_DIR, PgDb, _drop
from tests.migration_chain import linear_order, read

pytestmark = pytest.mark.pg

NEW_TABLES = ("projects", "agent_events", "decision_history")
MEMBERS_TABLES = ("members", "member_invitations", "member_grants", "member_login_sessions")


def _alembic(dsn, *args):
    env = {**os.environ, "SWARMDECK_MIGRATION_DSN": dsn}
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(BACKEND_DIR / "alembic.ini"), "-x", f"role={MIGRATOR}", *args],
        cwd=BACKEND_DIR, env=env, capture_output=True, text=True, check=False,
    )


def _tables(db):
    with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
        return {t for t in NEW_TABLES if conn.execute("SELECT to_regclass(%s)", (t,)).fetchone()[0] is not None}


def _chain_links(*revisions):
    """Проверяет, что перечисленные ревизии — подряд идущие звенья фактической цепочки.

    Ни одна из них не обязана быть головой: голову добавляют новые миграции, и тест о них знать не должен.
    """
    order = linear_order(read())
    start = order.index(revisions[0])
    assert order[start:start + len(revisions)] == list(revisions), (revisions, order[start:start + len(revisions)])


def test_up_down_up_0088_to_0092(pg_admin):
    parts, admin = pg_admin
    name = f"{_PREFIX}mig92_{int(time.time())}_{os.getpid()}_{secrets.token_hex(3)}"
    _chain_links("0088", "0089", "0090", "0091", "0092")
    admin.execute(f'CREATE DATABASE "{name}"')
    db = PgDb(name, parts)
    try:
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            conn.execute(f"GRANT CREATE ON SCHEMA public TO {MIGRATOR}")
        base = _alembic(db.sync_conninfo, "upgrade", "0088")
        assert base.returncode == 0, base.stderr[-2000:]
        assert _tables(db) == set()
        for rev, expected in (("0089", set()), ("0090", {"projects"}), ("0091", {"projects", "agent_events"}), ("0092", set(NEW_TABLES))):
            step = _alembic(db.sync_conninfo, "upgrade", rev)
            assert step.returncode == 0, (rev, step.stderr[-2000:])
            assert _tables(db) == expected, rev
        for rev, expected in (("0091", {"projects", "agent_events"}), ("0090", {"projects"}), ("0089", set()), ("0088", set())):
            step = _alembic(db.sync_conninfo, "downgrade", rev)
            assert step.returncode == 0, (rev, step.stderr[-2000:])
            assert _tables(db) == expected, rev
        again = _alembic(db.sync_conninfo, "upgrade", "0092")
        assert again.returncode == 0, again.stderr[-2000:]
        assert _tables(db) == set(NEW_TABLES)
    finally:
        _drop(admin, name)


def test_up_down_up_0093_members(pg_admin):
    parts, admin = pg_admin
    name = f"{_PREFIX}mig93_{int(time.time())}_{os.getpid()}_{secrets.token_hex(3)}"
    _chain_links("0092", "0093")
    admin.execute(f'CREATE DATABASE "{name}"')
    db = PgDb(name, parts)
    tables = MEMBERS_TABLES

    def present():
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            return {t for t in tables if conn.execute("SELECT to_regclass(%s)", (t,)).fetchone()[0] is not None}

    try:
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            conn.execute(f"GRANT CREATE ON SCHEMA public TO {MIGRATOR}")
        for rev, expected in (("0092", set()), ("0093", set(tables))):
            step = _alembic(db.sync_conninfo, "upgrade", rev)
            assert step.returncode == 0, (rev, step.stderr[-2000:])
            assert present() == expected, rev
        down = _alembic(db.sync_conninfo, "downgrade", "0092")
        assert down.returncode == 0, down.stderr[-2000:]
        assert present() == set()
        again = _alembic(db.sync_conninfo, "upgrade", "0093")
        assert again.returncode == 0, again.stderr[-2000:]
        assert present() == set(tables)
    finally:
        _drop(admin, name)
