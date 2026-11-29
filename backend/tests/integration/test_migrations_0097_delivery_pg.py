"""Миграция 0097: мягкий подъём обязательств доставки поверх старых `swarm_alerts` и откат.

Проверяем именно совместимость, а не только наличие колонок:
- старая строка с `sent_at` становится `delivered` и не переотправляется;
- старая неотправленная строка становится живым `pending` со сроком от `created_at`;
- текст и факт отправки откат не затрагивает; повторный подъём снова размечивает строки;
- новая строка получает безопасные значения по умолчанию (pending/0/24h).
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

COLUMNS = (
    "delivery_state", "attempt_no", "attempt_started_at", "next_attempt_at",
    "expires_at", "maybe_duplicate", "last_error",
)


def _alembic(dsn, *args):
    env = {**os.environ, "SWARMDECK_MIGRATION_DSN": dsn}
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(BACKEND_DIR / "alembic.ini"), "-x", f"role={MIGRATOR}", *args],
        cwd=BACKEND_DIR, env=env, capture_output=True, text=True, check=False,
    )


def _column_set(conn) -> set[str]:
    return {
        row[0]
        for row in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'swarm_alerts'"
        ).fetchall()
    }


def test_up_down_up_0097_soft_and_legacy_rows_readable(pg_admin):
    parts, admin = pg_admin
    name = f"{_PREFIX}mig97_{int(time.time())}_{os.getpid()}_{secrets.token_hex(3)}"
    order = linear_order(read())
    start = order.index("0096")
    assert order[start:start + 2] == ["0096", "0097"]  # звенья цепочки, голова может быть новее
    admin.execute(f'CREATE DATABASE "{name}"')
    db = PgDb(name, parts)
    sent_id, unsent_id, fresh_id = secrets.token_hex(16), secrets.token_hex(16), secrets.token_hex(16)
    # sent_at/created_at — фиксированные, чтобы сравнение после миграции было точным.
    created = "2026-11-20 12:00:00+00"
    sent = "2026-11-20 12:05:00+00"
    try:
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            conn.execute(f"GRANT CREATE ON SCHEMA public TO {MIGRATOR}")
        base = _alembic(db.sync_conninfo, "upgrade", "0096")
        assert base.returncode == 0, base.stderr[-2000:]
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            assert not (set(COLUMNS) & _column_set(conn))  # до 0097 колонок обязательства нет
            conn.execute(
                "INSERT INTO swarm_alerts (id, kind, key, text, created_at, sent_at) "
                "VALUES (%s, 'legacy', 'sent', 'старая отправленная', %s, %s)",
                (sent_id, created, sent),
            )
            conn.execute(
                "INSERT INTO swarm_alerts (id, kind, key, text, created_at) "
                "VALUES (%s, 'legacy', 'unsent', 'старая неотправленная', %s)",
                (unsent_id, created),
            )
        up = _alembic(db.sync_conninfo, "upgrade", "0097")
        assert up.returncode == 0, up.stderr[-2000:]
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            assert set(COLUMNS) <= _column_set(conn)
            assert conn.execute("SELECT to_regclass('ix_swarm_alerts_delivery')").fetchone()[0] is not None
            row = conn.execute(
                "SELECT delivery_state, attempt_no, maybe_duplicate, next_attempt_at, expires_at, text, sent_at "
                "FROM swarm_alerts WHERE id = %s",
                (sent_id,),
            ).fetchone()
            assert row[:3] == ("delivered", 0, False)
            assert row[5] == "старая отправленная" and row[6] is not None
            row = conn.execute(
                "SELECT delivery_state, attempt_no, maybe_duplicate, next_attempt_at, expires_at "
                "FROM swarm_alerts WHERE id = %s",
                (unsent_id,),
            ).fetchone()
            assert row[:3] == ("pending", 0, False)
            # срок и due привязаны к created_at, а не к моменту миграции
            assert conn.execute(
                "SELECT %s::timestamptz = %s::timestamptz, %s::timestamptz = (%s::timestamptz + interval '24 hours')",
                (row[3], created, row[4], created),
            ).fetchone() == (True, True)
            # новая строка после 0097 получает безопасные значения по умолчанию
            conn.execute(
                "INSERT INTO swarm_alerts (id, kind, key, text) VALUES (%s, 'fresh', 'fresh', 'новая')",
                (fresh_id,),
            )
            fresh = conn.execute(
                "SELECT delivery_state, attempt_no, maybe_duplicate, last_error, "
                "expires_at > now() + interval '23 hours' FROM swarm_alerts WHERE id = %s",
                (fresh_id,),
            ).fetchone()
            assert fresh == ("pending", 0, False, None, True)
        down = _alembic(db.sync_conninfo, "downgrade", "0096")
        assert down.returncode == 0, down.stderr[-2000:]
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            assert not (set(COLUMNS) & _column_set(conn))
            assert conn.execute("SELECT to_regclass('ix_swarm_alerts_delivery')").fetchone()[0] is None
            # текст и факт отправки не потеряны откатом
            assert conn.execute(
                "SELECT text, sent_at IS NOT NULL FROM swarm_alerts WHERE id = %s", (sent_id,)
            ).fetchone() == ("старая отправленная", True)
            assert conn.execute(
                "SELECT text, sent_at IS NULL FROM swarm_alerts WHERE id = %s", (unsent_id,)
            ).fetchone() == ("старая неотправленная", True)
        again = _alembic(db.sync_conninfo, "upgrade", "0097")
        assert again.returncode == 0, again.stderr[-2000:]
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            assert conn.execute("SELECT delivery_state FROM swarm_alerts WHERE id = %s", (sent_id,)).fetchone() == ("delivered",)
            assert conn.execute("SELECT delivery_state FROM swarm_alerts WHERE id = %s", (unsent_id,)).fetchone() == ("pending",)
    finally:
        _drop(admin, name)