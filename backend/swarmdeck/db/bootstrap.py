"""Первичная настройка сервера БД и секретов: `python -m swarmdeck.db.bootstrap --out КАТАЛОГ`.

Запускает администратор БД (подключение берётся из обычных переменных libpq: PGHOST, PGUSER, …; строка администратора в аргументы
не передаётся). Создаёт базу, роли из `roles.py`, отдельные логины (рабочий процесс, мигратор, бэкап, очистка, проверка
восстановления) со случайными паролями и пишет секретные файлы (каталог 700, файлы 600) в `--out`. Идемпотентно и безопасно:
существующие логины и файлы не трогаются — пароли не меняются и не перезаписываются. Пароли и ключи в вывод не попадают."""

from __future__ import annotations

import argparse
import os
import secrets
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from swarmdeck.db.roles import BACKUP, MIGRATOR, RETENTION, RUNTIME, bootstrap_sql

KEY_FILES = {"csrf.key": 40, "feed.key": 40, "master.key": 32, "hmac.key": 32}  # разные ключи; master и hmac — ровно 32 байта


@dataclass(frozen=True)
class Login:
    suffix: str
    member_of: str | None  # None: логин не входит ни в одну роль (только CREATEDB)
    file: str  # имя секретного файла со строкой подключения (или None: пишется в swarmdeck.env)
    createdb: bool = False
    bypassrls: bool = False  # только чтение, но без этого pg_dump падает на таблицах с защитой строк


GROUP_ROLES = frozenset({RUNTIME, MIGRATOR, BACKUP, RETENTION})
LOGINS = (
    Login("app", RUNTIME, "swarmdeck.env"),
    Login("migrator", MIGRATOR, "migration.dsn"),
    Login("backup", BACKUP, "backup.dsn", bypassrls=True),
    Login("retention", RETENTION, "retention.dsn"),
    Login("restore", None, "restore_test.dsn", createdb=True),  # временной БД нужно CREATEDB, а читать рабочие данные — нет
)


@dataclass(frozen=True)
class Report:
    created_logins: tuple[str, ...]
    existing_logins: tuple[str, ...]
    written_files: tuple[str, ...]
    kept_files: tuple[str, ...]
    orphaned_logins: tuple[str, ...] = ()  # логин есть, а файла с паролем нет (прерванный прежний запуск): нужен `--rotate-missing`


def _write_secret(directory: Path, name: str, data: bytes, written: list[str], kept: list[str]) -> None:
    path = directory / name
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        kept.append(name)
        return
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    written.append(name)


def _dsn(kind: str, user: str, password: str, host: str, port: int, db: str) -> str:
    """URL для asyncpg (рабочий процесс и очистка), libpq-строка для остальных."""
    if kind in ("app", "retention"):
        return f"postgresql+asyncpg://{quote(user)}:{quote(password)}@{host}:{port}/{quote(db)}"
    if kind == "migrator":
        return f"postgresql://{quote(user)}:{quote(password)}@{host}:{port}/{quote(db)}"
    return f"host={host} port={port} user={user} password={password} dbname={db}"


def bootstrap(
    admin_conninfo: str, *, db: str, prefix: str, out: Path, host: str, port: int, owner_id: uuid.UUID | None = None, backup_dir: Path | None = None,
    rotate_missing: bool = False,
) -> Report:
    """`admin_conninfo` — libpq-строка администратора БД (может быть пустой: тогда PGHOST/PGUSER…); имя базы в ней подменяется."""
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(out, 0o700)
    with psycopg.connect(make_conninfo(admin_conninfo, dbname="postgres"), autocommit=True, connect_timeout=5) as admin:
        if not admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (db,)).fetchone():
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db)))
    created: list[str] = []
    existing: list[str] = []
    orphaned: list[str] = []
    passwords: dict[str, str] = {}
    with psycopg.connect(make_conninfo(admin_conninfo, dbname=db), autocommit=True, connect_timeout=5) as target:
        target.execute(bootstrap_sql())
        for login in LOGINS:
            name = f"{prefix}_{login.suffix}"
            if name in GROUP_ROLES:
                raise SystemExit(f"имя логина {name} совпадает с групповой ролью: задайте другой --prefix")
            if target.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,)).fetchone():
                if (out / login.file).exists():
                    existing.append(name)
                    continue
                if not rotate_missing:
                    existing.append(name)
                    orphaned.append(name)
                    continue
                # файла нет, значит прежний пароль не знает никто: заменить его безопасно (прерванный запуск или потерянный файл)
                password = secrets.token_hex(24)
                target.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(sql.Identifier(name), sql.Literal(password)))
                created.append(name)
                passwords[login.suffix] = password
                continue
            password = secrets.token_hex(24)
            options = sql.SQL((" CREATEDB" if login.createdb else "") + (" BYPASSRLS" if login.bypassrls else ""))
            member = sql.SQL(" IN ROLE {}").format(sql.Identifier(login.member_of)) if login.member_of else sql.SQL("")
            target.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}{}{}").format(sql.Identifier(name), sql.Literal(password), member, options))
            created.append(name)
            passwords[login.suffix] = password
    written: list[str] = []
    kept: list[str] = []
    for login in LOGINS:
        name = f"{prefix}_{login.suffix}"
        if login.suffix not in passwords:
            kept.append(login.file)  # логин уже был: его пароль нам неизвестен и не меняется, файл не пишется
            continue
        text = _dsn(login.suffix, name, passwords[login.suffix], host, port, db)
        if login.suffix == "app":
            text = "\n".join([
                f"SWARMDECK_DATABASE_URL={text}", f"SWARMDECK_OWNER_ID={owner_id or uuid.uuid4()}",
                f"SWARMDECK_CSRF_KEY_FILE={out / 'csrf.key'}", f"SWARMDECK_FEED_KEY_FILE={out / 'feed.key'}",
                f"SWARMDECK_MASTER_KEY_FILE={out / 'master.key'}", f"SWARMDECK_HMAC_KEY_FILE={out / 'hmac.key'}",
                f"SWARMDECK_BACKUP_DIR={backup_dir or out.parent / 'backups'}", f"SWARMDECK_BACKUP_DSN_FILE={out / 'backup.dsn'}", f"SWARMDECK_RETENTION_DSN_FILE={out / 'retention.dsn'}",
                f"SWARMDECK_RESTORE_TEST_DSN_FILE={out / 'restore_test.dsn'}", ""])
        _write_secret(out, login.file, text.encode(), written, kept)
    for name, size in KEY_FILES.items():
        _write_secret(out, name, secrets.token_bytes(size), written, kept)
    return Report(tuple(created), tuple(existing), tuple(written), tuple(kept), tuple(orphaned))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m swarmdeck.db.bootstrap", description=__doc__.split("\n")[0])
    parser.add_argument("--out", required=True, type=Path, help="каталог для секретных файлов (будет создан с правами 700)")
    parser.add_argument("--db", default="swarmdeck")
    parser.add_argument("--prefix", default="swarmdeck_login", help="префикс имён логинов")
    parser.add_argument("--host", default="127.0.0.1", help="адрес БД для строк подключения")
    parser.add_argument("--port", default=5432, type=int)
    parser.add_argument("--backups", type=Path, default=None, help="каталог бэкапов (по умолчанию рядом с --out, создаётся при первом бэкапе)")
    parser.add_argument("--rotate-missing", action="store_true", help="для логинов, которые есть в БД, но без файла с паролем (прерванный запуск): задать новый пароль и записать файл")
    args = parser.parse_args(argv)
    try:
        report = bootstrap("", db=args.db, prefix=args.prefix, out=args.out, host=args.host, port=args.port, backup_dir=args.backups, rotate_missing=args.rotate_missing)
    except psycopg.Error as exc:
        print(f"Не удалось подключиться к PostgreSQL администратором ({type(exc).__name__}): задайте PGHOST/PGUSER или запустите от пользователя postgres.", file=sys.stderr)
        return 2
    print(f"База «{args.db}» и роли готовы. Создано логинов: {len(report.created_logins)}, уже были: {len(report.existing_logins)}.")
    if report.orphaned_logins:
        print(f"ВНИМАНИЕ: логины есть, а файлов с паролями нет: {', '.join(report.orphaned_logins)}. Если прежний запуск прервался — повторите с --rotate-missing (пароли этих логинов будут заменены).", file=sys.stderr)
    print(f"Записано файлов: {', '.join(report.written_files) or '—'}; не тронуто (уже есть): {', '.join(report.kept_files) or '—'}.")
    print(f"Дальше: миграции — SWARMDECK_MIGRATION_DSN=\"$(cat {args.out}/migration.dsn)\" SWARMDECK_MIGRATOR_ROLE=swarmdeck_migrator alembic upgrade head;")
    print("затем python -m swarmdeck.set_password и python -m swarmdeck.doctor (с переменными из swarmdeck.env).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
