"""Проверка восстановления (К12): архив разворачивается во временную БД, число строк каждой таблицы сверяется с тем, что записано
в архиве в точке снимка, временная БД удаляется. Ничего не меняет в рабочей базе и не трогает рабочие данные."""

from __future__ import annotations

import logging
import tempfile
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg import sql

from swarmdeck.ops.backup import BackupError, PgTarget, read_rowcounts, row_counts, verify_archive
from swarmdeck.ops.restore import RestoreRefused, restore_backup

log = logging.getLogger("swarmdeck.restore_check")

# restore сам добавляет hold'ы нетерминальным задачам (карантин), поэтому число строк в этой таблице меняется по замыслу
QUARANTINE_TABLES = frozenset({"task_holds"})


@dataclass(frozen=True)
class RestoreCheck:
    ok: bool
    tables: int
    mismatches: tuple[str, ...]
    note: str | None = None


def drop_database(admin: PgTarget, name: str) -> None:
    with psycopg.connect(admin.with_db("postgres").conninfo(), autocommit=True) as conn:
        try:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name)))
        except psycopg.errors.ObjectInUse:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def _exists(admin: PgTarget, name: str) -> bool:
    with psycopg.connect(admin.with_db("postgres").conninfo(), autocommit=True) as conn:
        return conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone() is not None


def check_restore(archive: Path, *, admin: PgTarget, new_db: str) -> RestoreCheck:
    """Восстанавливает `archive` в новую БД `new_db`, сверяет числа строк, удаляет `new_db` — и только её, и только если создана здесь."""
    report = verify_archive(archive)
    if not report.ok:
        return RestoreCheck(False, 0, tuple(report.problems), "архив не прошёл проверку")
    try:
        expected = read_rowcounts(archive)
    except BackupError as exc:
        return RestoreCheck(False, 0, (str(exc),), "числа строк в архиве не читаются")
    if _exists(admin, new_db):
        return RestoreCheck(False, 0, (), "временная база с таким именем уже есть: чужую базу не трогаем")
    created = False  # удаляем только базу, которую создал и вернул успешно этот вызов: остальные случаи restore_backup чистит сам
    try:
        # Файлы артефактов разворачиваются во временный закрытый каталог (restore без каталога отказывает на архиве с артефактами,
        # и недельная проверка падала бы всякий раз, когда у системы есть артефакты); каталог удаляется вместе с проверкой.
        with tempfile.TemporaryDirectory(prefix="swd-restore-check-") as scratch:
            restore_backup(archive, admin=admin, new_db=new_db, artifact_root=Path(scratch).resolve() / "store")
            created = True
            with psycopg.connect(admin.with_db(new_db).conninfo()) as conn:
                actual = row_counts(conn)
    except RestoreRefused as refused:
        return RestoreCheck(False, 0, (refused.reason, *refused.problems), "восстановление отклонено")
    finally:
        if created:
            drop_database(admin, new_db)
    if expected is None:
        return RestoreCheck(True, len(actual), (), "в архиве нет чисел строк (старый формат): сверка строк не выполнялась")
    mismatches = [
        f"{table}: в архиве {count}, после восстановления {actual.get(table)}"
        for table, count in sorted(expected.items())
        if table not in QUARANTINE_TABLES and actual.get(table) != count
    ]
    mismatches += [f"{table}: есть после восстановления, но не записана в архиве" for table in sorted(set(actual) - set(expected))]
    return RestoreCheck(not mismatches, len(expected), tuple(mismatches))
