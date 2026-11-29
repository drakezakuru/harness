#!/usr/bin/env python3
"""Генерирует декларации прав ролей из чистой БД, где прогнаны все миграции.

Создаёт временную базу, применяет `alembic upgrade heads` от schema_migrator,
снимает фактические права `swarmdeck_runtime` и `swarmdeck_retention` и пишет
`swarmdeck/db/grants/runtime.py` / `retention.py`.

    sudo -u postgres .venv/bin/python scripts/generate_grants.py
    sudo -u postgres .venv/bin/python scripts/generate_grants.py --check

`--check` ничего не пишет и возвращает 1, если файлы разошлись с миграциями.
"""

from __future__ import annotations

import argparse
import difflib
import getpass
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from swarmdeck.db.grants._introspect import snapshot  # noqa: E402
from swarmdeck.db.grants._model import RoleGrants  # noqa: E402
from swarmdeck.db.roles import MIGRATOR, RETENTION, RUNTIME, ensure_roles_sql  # noqa: E402

OUT_DIR = BACKEND / "swarmdeck" / "db" / "grants"
ROLE_FILES = {RUNTIME: "runtime.py", RETENTION: "retention.py"}
ROLE_CONSTANTS = {RUNTIME: "RUNTIME", RETENTION: "RETENTION"}


def default_admin_dsn() -> str:
    return os.environ.get("SWARMDECK_TEST_PG_ADMIN_DSN") or (
        f"postgresql://{getpass.getuser()}@/postgres?host=/var/run/postgresql"
    )


def _url(parts: dict[str, str], dbname: str) -> str:
    """DSN-URL для alembic: libpq-строку SQLAlchemy не разбирает."""
    user = quote(parts.get("user", ""), safe="")
    password = f":{quote(parts['password'], safe='')}" if parts.get("password") else ""
    host = parts.get("host", "")
    db = quote(dbname, safe="")
    if host.startswith("/"):
        port = f"&port={parts['port']}" if parts.get("port") else ""
        return f"postgresql://{user}{password}@/{db}?host={quote(host, safe='/')}{port}"
    port = f":{parts['port']}" if parts.get("port") else ""
    return f"postgresql://{user}{password}@{host}{port}/{db}"


def _quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _privileges(values) -> str:
    if not values:
        return "frozenset()"
    return "frozenset({" + ", ".join(_quote(value) for value in sorted(values)) + "})"


def render(role: str, grants: RoleGrants) -> str:
    lines = [
        '"""Права роли — сгенерировано scripts/generate_grants.py из чистой БД после миграций.',
        "",
        "Не редактировать вручную: измените миграции и перегенерируйте.",
        '"""',
        "",
        f"from swarmdeck.db.roles import {ROLE_CONSTANTS[role]}",
        "",
        f"ROLE = {ROLE_CONSTANTS[role]}",
        "",
        "TABLES = {",
    ]
    for table in sorted(grants.tables):
        lines.append(f"    {_quote(table)}: {_privileges(grants.tables[table])},")
    lines += ["}", "", "COLUMNS = {"]
    for table, privilege in sorted(grants.columns):
        lines.append(f"    ({_quote(table)}, {_quote(privilege)}): {_privileges(grants.columns[(table, privilege)])},")
    lines += ["}", "", "SEQUENCES = {"]
    for sequence in sorted(grants.sequences):
        lines.append(f"    {_quote(sequence)}: {_privileges(grants.sequences[sequence])},")
    lines += ["}", ""]
    return "\n".join(lines)


def _migrate(dsn: str) -> None:
    env = {**os.environ, "SWARMDECK_MIGRATION_DSN": dsn}
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(BACKEND / "alembic.ini"),
            "-x",
            f"role={MIGRATOR}",
            "upgrade",
            "heads",
        ],
        cwd=BACKEND,
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise SystemExit("alembic upgrade heads не прошёл:\n" + proc.stderr[-4000:])


def generate(admin_dsn: str) -> dict[str, RoleGrants]:
    parts = conninfo_to_dict(admin_dsn)
    name = f"swd_grants_{os.getpid()}_{secrets.token_hex(3)}"
    admin = psycopg.connect(make_conninfo(**parts), autocommit=True, connect_timeout=10)
    try:
        admin.execute(ensure_roles_sql())
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        dsn = _url(parts, name)
        try:
            with psycopg.connect(dsn, autocommit=True) as scratch:
                scratch.execute(f"GRANT CREATE ON SCHEMA public TO {MIGRATOR}")
            _migrate(dsn)
            with psycopg.connect(dsn, autocommit=True) as scratch:
                return {role: snapshot(scratch, role) for role in ROLE_FILES}
        finally:
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
    finally:
        admin.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn", help="админский DSN PostgreSQL (по умолчанию локальный сокет)")
    parser.add_argument("--out", type=Path, default=OUT_DIR, help=f"каталог деклараций (по умолчанию {OUT_DIR})")
    parser.add_argument("--check", action="store_true", help="только сравнить с файлами, ничего не писать")
    args = parser.parse_args(argv)

    snapshots = generate(args.dsn or default_admin_dsn())
    status = 0
    for role, filename in ROLE_FILES.items():
        path = args.out / filename
        rendered = render(role, snapshots[role])
        if args.check:
            current = path.read_text() if path.exists() else ""
            if current != rendered:
                status = 1
                print(f"{filename}: расхождение с чистой БД")
                print("".join(difflib.unified_diff(
                    current.splitlines(keepends=True), rendered.splitlines(keepends=True),
                    fromfile=str(path), tofile="generated",
                )))
        else:
            path.write_text(rendered)
            print(f"{filename}: таблиц {len(snapshots[role].tables)}, "
                  f"колоночных прав {len(snapshots[role].columns)}, "
                  f"последовательностей {len(snapshots[role].sequences)}")
    return status


if __name__ == "__main__":
    raise SystemExit(main())