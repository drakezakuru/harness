"""Ручные операции с копиями: `python -m swarmdeck.ops backup|verify [ФАЙЛ]|check-restore [ФАЙЛ]|restore ФАЙЛ --new-db ИМЯ`.

Строки подключения и каталоги берутся из тех же переменных, что и у службы (`SWARMDECK_BACKUP_DIR`, `SWARMDECK_BACKUP_DSN_FILE`,
`SWARMDECK_RESTORE_TEST_DSN_FILE`, `SWARMDECK_ARTIFACT_DIR`); пароли в вывод не попадают."""

from __future__ import annotations

import argparse
import os
import sys
import uuid
from pathlib import Path

from swarmdeck.config import ConfigError, read_secret_file
from swarmdeck.ops.backup import (
    ARCHIVE_PREFIX,
    ARCHIVE_SUFFIX,
    BackupError,
    PgTarget,
    create_backup,
    prune_backups,
    verify_archive,
)
from swarmdeck.ops.restore import RestoreRefused, restore_backup
from swarmdeck.ops.restore_check import check_restore


def _env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} не задан")
    return value


def _target(var: str) -> PgTarget:
    return PgTarget.from_conninfo(read_secret_file(var, _env(var)).decode("utf-8").strip())


def _latest(directory: Path) -> Path:
    found = sorted(directory.glob(f"{ARCHIVE_PREFIX}*{ARCHIVE_SUFFIX}"))
    if not found:
        raise BackupError(f"в {directory} нет копий")
    return found[-1]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m swarmdeck.ops", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("backup", help="снять копию и применить политику хранения (48 ч все, старше — по одной в сутки, старше 30 дней — удалить)")
    verify = sub.add_parser("verify", help="проверить архив без восстановления")
    verify.add_argument("archive", type=Path, nargs="?")
    check = sub.add_parser("check-restore", help="восстановить во временную БД, сверить строки, удалить её")
    check.add_argument("archive", type=Path, nargs="?")
    restore = sub.add_parser("restore", help="развернуть копию в НОВУЮ базу (в карантине: пауза); замену рабочей базы делает deploy/restore-server.sh")
    restore.add_argument("archive", type=Path)
    restore.add_argument("--new-db", required=True)
    restore.add_argument("--artifact-root", type=Path, default=None, help="новый пустой каталог для файлов артефактов")
    args = parser.parse_args(argv)
    try:
        directory = Path(_env("SWARMDECK_BACKUP_DIR"))
        if args.command == "backup":
            artifacts = os.environ.get("SWARMDECK_ARTIFACT_DIR", "").strip()
            # keep=None: счётная ротация (7 копий) отключена — хранением управляет политика владельца ниже
            result = create_backup(_target("SWARMDECK_BACKUP_DSN_FILE"), directory, artifact_root=Path(artifacts) if artifacts else None, keep=None)
            removed = prune_backups(directory)  # только после успешной проверенной копии; create_backup при ошибке сюда не дойдёт
            print(f"копия: {result.path.name}; удалено старых: {len(removed)}")
            return 0
        if args.command == "restore":
            state = restore_backup(args.archive, admin=_target("SWARMDECK_RESTORE_TEST_DSN_FILE"), new_db=args.new_db, artifact_root=args.artifact_root)
            print(f"восстановлено в {args.new_db}: {state.state.value}; restore_epoch {state.restore_epoch}; неизвестных исходов: {len(state.reconciliation_operation_ids)}")
            return 0
        archive = args.archive or _latest(directory)
        if args.command == "verify":
            report = verify_archive(archive)
            print(("архив исправен: " if report.ok else "архив НЕ исправен: ") + archive.name)
            for problem in report.problems:
                print(f"  - {problem}")
            return 0 if report.ok else 1
        result = check_restore(archive, admin=_target("SWARMDECK_RESTORE_TEST_DSN_FILE"), new_db=f"swd_check_{uuid.uuid4().hex[:12]}")
        print(("восстановление проверено: " if result.ok else "восстановление НЕ прошло: ") + f"таблиц {result.tables}" + (f"; {result.note}" if result.note else ""))
        for mismatch in result.mismatches:
            print(f"  - {mismatch}")
        return 0 if result.ok else 1
    except RestoreRefused as exc:
        print(f"восстановление отклонено: {exc.reason}" + "".join(f"\n  - {p}" for p in exc.problems), file=sys.stderr)
        return 1
    except (ConfigError, BackupError) as exc:
        print(f"ошибка: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
