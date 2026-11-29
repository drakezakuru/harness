#!/usr/bin/env python3
"""Restore drill (P43): архив → отдельная БД → проверка alembic и ключевых таблиц.

Не трогает рабочую БД: создаёт новую базу, разворачивает в неё свежий архив
(через штатный swarmdeck.ops.restore.restore_backup, включая карантин restore_epoch),
сверяет:
  * schema_revision из manifest с alembic_version в восстановленной БД и с heads;
  * наличие и число строк ключевых таблиц с rowcounts.json из архива;
  * что restore оставил систему в паузе (paused=true, dispatch_ready=false).

По умолчанию временная БД удаляется; --keep оставляет её для разбора. Рабочие
данные и рабочая БД не изменяются. DSN читается из файла 600 и не печатается.

Пример:
    sudo -u swarmdeck env PYTHONPATH=/repo/backend:/repo \
        <repo>/backend/.venv/bin/python scripts/restore_drill.py \
        --archive /srv/swarmdeck/backups/swarmdeck-backup-....tar.gz \
        --admin-dsn-file /etc/swarmdeck/secrets/restore_test.dsn
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import stat
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_KEY_TABLES = (
    "alembic_version",
    "system_control",
    "tasks",
    "agent_runs",
    "agent_checkpoints",
    "artifacts",
    "artifact_pins",
    "journal_entries",
    "findings",
    "sources",
    "owner_sessions",
)
QUARANTINE_TABLES = frozenset({"task_holds"})


def _bootstrap(repo_backend: Path | None) -> Path:
    if repo_backend is None:
        here = Path(__file__).resolve()
        repo_backend = here.parents[1] if here.parent.name == "scripts" else Path.cwd()
    repo_backend = repo_backend.resolve()
    for entry in (repo_backend, repo_backend.parent):
        if str(entry) not in sys.path:
            sys.path.insert(0, str(entry))
    return repo_backend


def _read_secret_file(path: Path) -> str:
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise SystemExit(f"{path}: нужен обычный файл с правами 600")
    value = path.read_text(encoding="utf-8").strip()
    if not value:
        raise SystemExit(f"{path}: пуст")
    return value


def _latest(directory: Path, prefix: str, suffix: str) -> Path:
    found = sorted(
        path
        for path in directory.glob(f"{prefix}*{suffix}")
        if path.is_file() and not path.is_symlink()
    )
    if not found:
        raise SystemExit(f"{directory}: нет архивов {prefix}*{suffix}")
    return found[-1]


def run(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    repo_backend = _bootstrap(args.repo_backend)
    try:
        import psycopg
        from alembic.config import Config as AlembicConfig
        from alembic.script import ScriptDirectory
        from psycopg import sql

        from swarmdeck.ops.backup import (
            ARCHIVE_PREFIX,
            ARCHIVE_SUFFIX,
            PgTarget,
            read_rowcounts,
            row_counts,
            verify_archive,
        )
        from swarmdeck.ops.restore import RestoreRefused, restore_backup
    except ImportError as exc:
        raise SystemExit(
            f"не импортируются зависимости восстановления: {exc}"
        ) from None

    archive = args.archive or _latest(
        args.backup_dir
        or Path(os.environ.get("SWARMDECK_BACKUP_DIR", "/srv/swarmdeck/backups")),
        ARCHIVE_PREFIX,
        ARCHIVE_SUFFIX,
    )
    if not archive.is_file():
        raise SystemExit(f"{archive}: не файл")

    admin_value = args.admin_dsn or (
        _read_secret_file(args.admin_dsn_file) if args.admin_dsn_file else None
    )
    if not admin_value:
        raise SystemExit("нужен --admin-dsn-file (600) или --admin-dsn")
    admin = PgTarget.from_conninfo(admin_value, dbname="postgres")

    alembic_ini = repo_backend / "alembic.ini"
    heads = set(
        ScriptDirectory.from_config(AlembicConfig(str(alembic_ini))).get_heads()
    )

    report = verify_archive(archive)
    if not report.ok or report.manifest is None:
        return 1, {
            "ok": False,
            "archive": str(archive),
            "problems": list(report.problems),
        }
    manifest = report.manifest
    if manifest.schema_revision not in heads:
        return 1, {
            "ok": False,
            "archive": str(archive),
            "error": "schema_revision архива не является head",
            "schema_revision": manifest.schema_revision,
            "heads": sorted(heads),
        }

    expected = read_rowcounts(archive)
    database = (
        args.db_name
        or f"swd_restore_drill_{datetime.now(UTC):%Y%m%d%H%M%S}_{secrets.token_hex(3)}"
    )
    db_name = database

    with psycopg.connect(admin.with_db("postgres").conninfo(), autocommit=True) as conn:
        if conn.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s", (db_name,)
        ).fetchone():
            return 1, {"ok": False, "error": "target_exists", "database": db_name}

    result: dict[str, Any] = {
        "ok": False,
        "archive": str(archive),
        "backup_id": manifest.backup_id,
        "database": db_name,
        "schema_revision": manifest.schema_revision,
        "alembic_heads": sorted(heads),
        "started_at": datetime.now(UTC).isoformat(),
        "key_tables": {},
        "mismatches": [],
    }
    scratch = Path(tempfile.mkdtemp(prefix="swd-restore-drill-"))
    artifact_root = scratch / "store"
    created = False
    try:
        state = restore_backup(
            archive,
            admin=admin,
            new_db=db_name,
            artifact_root=artifact_root,
        )
        created = True
        result["restore_state"] = state.state.value
        result["restore_epoch"] = state.restore_epoch

        with psycopg.connect(admin.with_db(db_name).conninfo()) as conn:
            restored_row = conn.execute(
                "SELECT version_num FROM alembic_version"
            ).fetchone()
            restored = str(restored_row[0]) if restored_row else None
            result["restored_revision"] = restored
            if restored != manifest.schema_revision:
                result["mismatches"].append(
                    f"alembic_version: в архиве {manifest.schema_revision}, после восстановления {restored}"
                )
            if restored not in heads:
                result["mismatches"].append(
                    f"alembic_version {restored}: не head {sorted(heads)}"
                )

            actual = row_counts(conn)
            for table in args.key_table:
                exists = conn.execute(
                    "SELECT to_regclass(%s) IS NOT NULL", (f"public.{table}",)
                ).fetchone()[0]
                if not exists:
                    result["key_tables"][table] = {"exists": False}
                    result["mismatches"].append(
                        f"{table}: ключевой таблицы нет после восстановления"
                    )
                    continue
                count = actual.get(table)
                expected_count = None if expected is None else expected.get(table)
                result["key_tables"][table] = {
                    "exists": True,
                    "rows": count,
                    "archive_rows": expected_count,
                }
                if expected_count is not None and count != expected_count:
                    result["mismatches"].append(
                        f"{table}: в архиве {expected_count}, после восстановления {count}"
                    )

            if expected is not None:
                for table, count in sorted(expected.items()):
                    if table in QUARANTINE_TABLES:
                        continue
                    if actual.get(table) != count:
                        message = f"{table}: в архиве {count}, после восстановления {actual.get(table)}"
                        if message not in result["mismatches"]:
                            result["mismatches"].append(message)
                for table in sorted(set(actual) - set(expected)):
                    result["mismatches"].append(
                        f"{table}: есть после восстановления, но не записана в архиве"
                    )

            control = conn.execute(
                "SELECT paused, dispatch_ready FROM system_control"
            ).fetchone()
            result["quarantine"] = {
                "paused": bool(control[0]) if control else None,
                "dispatch_ready": bool(control[1]) if control else None,
            }
            if control is None or not control[0] or control[1]:
                result["mismatches"].append(
                    "карантин restore: system_control не в паузе"
                )
    except RestoreRefused as exc:
        result["error"] = exc.reason
        result["problems"] = list(exc.problems)
    except Exception as exc:  # noqa: BLE001 - drill обязан вернуть отчёт, а не traceback с DSN
        result["error"] = f"{exc.__class__.__name__}: {exc}"
    finally:
        if created and not args.keep:
            try:
                with psycopg.connect(
                    admin.with_db("postgres").conninfo(), autocommit=True
                ) as conn:
                    conn.execute(
                        sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                            sql.Identifier(db_name)
                        )
                    )
                result["dropped"] = True
            except Exception as exc:  # noqa: BLE001
                result["dropped"] = False
                result["drop_error"] = f"{exc.__class__.__name__}: {exc}"
        else:
            result["dropped"] = False
        if not args.keep:
            shutil.rmtree(scratch, ignore_errors=True)
        else:
            result["artifact_root"] = str(artifact_root)

    if created and not args.keep and not result.get("dropped"):
        result["mismatches"].append("временная БД не удалена")
    result["ok"] = not result["mismatches"] and "error" not in result
    result["finished_at"] = datetime.now(UTC).isoformat()
    return (0 if result["ok"] else 1), result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--archive", type=Path, help="архив; по умолчанию самый новый в --backup-dir"
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=Path(os.environ["SWARMDECK_BACKUP_DIR"])
        if os.environ.get("SWARMDECK_BACKUP_DIR")
        else None,
    )
    parser.add_argument(
        "--admin-dsn-file",
        type=Path,
        default=Path(os.environ["SWARMDECK_RESTORE_TEST_DSN_FILE"])
        if os.environ.get("SWARMDECK_RESTORE_TEST_DSN_FILE")
        else None,
        help="файл 600 с libpq DSN роли CREATEDB",
    )
    parser.add_argument(
        "--admin-dsn", help="DSN строкой (не печатается); лучше --admin-dsn-file"
    )
    parser.add_argument(
        "--db-name", help="имя отдельной БД; по умолчанию swd_restore_drill_<utc>_<hex>"
    )
    parser.add_argument(
        "--key-table",
        action="append",
        default=[],
        help=f"ключевая таблица; можно несколько раз (по умолчанию: {', '.join(DEFAULT_KEY_TABLES)})",
    )
    parser.add_argument(
        "--keep",
        action="store_true",
        help="оставить временную БД и каталог артефактов для разбора",
    )
    parser.add_argument(
        "--repo-backend",
        type=Path,
        help="путь к backend репозитория (по умолчанию рядом со scripts/)",
    )
    args = parser.parse_args(argv)
    if not args.key_table:
        args.key_table = list(DEFAULT_KEY_TABLES)

    code, result = run(args)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
