"""Восстановление из бэкапа: только в НОВУЮ БД, сразу в паузе, с новым restore_epoch (→ B25).

Из архива не наследуются действующие полномочия: lease'ы отозваны, незавершённые задачи получают
hold `restore`, отправленные-но-неподтверждённые операции становятся `unknown` и требуют сверки.
Ничего не отправляется и не возобновляется само; снять паузу может только решение владельца.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tarfile
import tempfile
import uuid
from pathlib import Path

import psycopg
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg import sql

from swarmdeck.ops.backup import (
    ARTIFACT_PREFIX,
    DUMP_REF,
    BackupError,
    PgTarget,
    _run,
    _tool,
    verify_archive,
)
from swarmdeck.wire import c16_backup as w

ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"
RESTORE_REASON = w.RESTORE_REASON


class RestoreRefused(Exception):
    def __init__(self, reason: str, problems: tuple[str, ...] = ()) -> None:
        super().__init__(reason)
        self.reason = reason
        self.problems = problems


def schema_heads() -> set[str]:
    return set(ScriptDirectory.from_config(Config(str(ALEMBIC_INI))).get_heads())


_QUARANTINE = [
    """UPDATE system_control SET paused = true, pause_reason = %(reason)s, dispatch_ready = false,
        restore_epoch = restore_epoch + 1, restore_id = %(rid)s, revision = revision + 1,
        updated_at = now()""",
    # прежние полномочия недействительны: запуски потеряны, lease'ы отозваны, лидерство истекло
    """UPDATE agent_runs SET lease_state = 'revoked', revision = revision + 1,
        status = CASE WHEN status IN ('starting', 'running', 'stopping') THEN 'lost' ELSE status END,
        finished_at = COALESCE(finished_at, now()) WHERE lease_state = 'active'""",
    "UPDATE leader_leases SET expires_at = now() - interval '1 second', revision = revision + 1",
    "UPDATE telegram_broker_leases SET expires_at = now() - interval '1 second', epoch = epoch + 1",
    "UPDATE telegram_assignments SET revoked = true, revision = revision + 1 WHERE revoked = false",
    "UPDATE telegram_effects SET state = 'unknown', revision = revision + 1 WHERE state = 'dispatched'",
    "UPDATE telegram_effects SET state = 'cancelled', revision = revision + 1 WHERE state IN ('preview', 'queued')",
    "UPDATE telegram_media_jobs SET state = 'unknown', revision = revision + 1 WHERE state = 'dispatched'",
    "UPDATE telegram_media_jobs SET state = 'cancelled', revision = revision + 1 WHERE state = 'queued'", 
    # ресурсные lease'ы архива не освобождаются сами: остаются занятыми (orphaned) до подтверждения отсутствия процесса
    """UPDATE resource_leases SET state = 'orphaned', revision = revision + 1
        WHERE state IN ('reserved', 'active')""",
    # нетерминальные задачи — на hold restore; исполнитель потерян, возвращаются в queued/waiting
    """INSERT INTO task_holds (hold_id, task_id, kind, reason)
        SELECT gen_random_uuid(), id, 'restore', %(reason)s FROM tasks
        WHERE state NOT IN ('done', 'failed', 'cancelled')""",
    """UPDATE tasks SET resume_state = COALESCE(resume_state, CASE state WHEN 'waiting' THEN 'waiting' ELSE 'queued' END),
        state = 'paused', active_run_id = NULL, revision = revision + 1, updated_at = now()
        WHERE state NOT IN ('done', 'failed', 'cancelled', 'paused') OR (state = 'paused' AND active_run_id IS NOT NULL)""",
    # отправлено, но исход неизвестен: никаких повторов, только сверка
    """UPDATE operation_attempts SET state = 'final', outcome = 'unknown', sent = 'unknown',
        finished_at = now() WHERE state = 'dispatched'""",
]
_MARK_UNKNOWN = """UPDATE external_operations SET state = 'unknown', unknown_reason = %(reason)s,
    reconciliation_due_at = now(), revision = revision + 1, updated_at = now()
    WHERE state = 'dispatched' RETURNING operation_id"""


def _extract_artifacts(archive: Path, manifest: w.BackupManifest, root: Path, written: list[Path]) -> None:
    """Blob'ы архива — в новый пустой каталог хранилища (каталог 0700, файлы 0600); существующее не перезаписывается."""
    with tarfile.open(archive, "r:gz") as tar:
        for entry in manifest.files:
            if not entry.entry_ref.startswith(ARTIFACT_PREFIX):
                continue
            member = tar.getmember(entry.entry_ref)
            target = root.joinpath(*entry.entry_ref.removeprefix(ARTIFACT_PREFIX).split("/"))
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            source = tar.extractfile(member)
            if source is None:
                raise BackupError("артефакт не читается")
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            written.append(target)
            with os.fdopen(fd, "wb") as out:
                shutil.copyfileobj(source, out)


def restore_backup(archive: Path, *, admin: PgTarget, new_db: str, artifact_root: Path | None = None) -> w.RestoreState:
    """Разворачивает архив в НОВУЮ базу и ставит карантин (пауза, потеря запусков, неизвестные исходы).

    Объекты (`pg_restore --no-owner`) окажутся во владении роли `admin`, а миграции идут от `swarmdeck_migrator`: для настоящего
    восстановления на сервере владельцев нужно передать мигратору (`REASSIGN OWNED BY <admin> TO swarmdeck_migrator` от суперпользователя)
    — это шаг будущей процедуры восстановления (`docs/12`). Недельная проверка (`restore_check`) временную базу удаляет и этого не требует."""
    report = verify_archive(archive)
    if not report.ok or report.manifest is None:
        raise RestoreRefused("archive_invalid", report.problems)
    manifest = report.manifest
    if manifest.schema_revision not in schema_heads():
        raise RestoreRefused("schema_incompatible")  # откат/миграция схемы — отдельный проверенный план

    has_artifacts = any(f.entry_ref.startswith(ARTIFACT_PREFIX) for f in manifest.files)
    if has_artifacts:
        if artifact_root is None:
            raise RestoreRefused("artifact_root_required")  # без каталога записи об артефактах остались бы без файлов
        if os.path.realpath(artifact_root) != os.path.abspath(artifact_root):
            raise RestoreRefused("artifact_root_symlink")  # путь с символическими ссылками мог бы вывести запись за пределы хранилища
        if artifact_root.exists() and (not artifact_root.is_dir() or any(artifact_root.iterdir())):
            raise RestoreRefused("artifact_root_not_empty")  # поверх существующего хранилища не восстанавливаем

    maintenance = admin.with_db("postgres")
    with psycopg.connect(maintenance.conninfo(), autocommit=True) as conn:
        if conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (new_db,)).fetchone():
            raise RestoreRefused("target_exists")  # поверх существующей БД не восстанавливаем
        try:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(new_db)))
        except psycopg.errors.DuplicateDatabase:
            raise RestoreRefused("target_exists") from None  # имя заняли между проверкой и созданием: чужая база, не наша

    target = admin.with_db(new_db)
    written: list[Path] = []
    try:
        with tempfile.TemporaryDirectory(prefix="swd-restore-") as tmp:
            os.chmod(tmp, 0o700)
            with tarfile.open(archive, "r:gz") as tar:
                tar.extract(DUMP_REF, tmp, filter="data")
            _run(
                [_tool("pg_restore"), "--no-owner", "--exit-on-error", f"--dbname={new_db}", str(Path(tmp) / DUMP_REF)],
                target.env(),
            )
        if has_artifacts:
            artifact_root.mkdir(mode=0o700, parents=True, exist_ok=True)  # type: ignore[union-attr]
            os.chmod(artifact_root, 0o700)  # type: ignore[arg-type]
            _extract_artifacts(archive, manifest, artifact_root, written)  # type: ignore[arg-type]
        restore_id = uuid.uuid4()
        with psycopg.connect(target.conninfo()) as conn:
            params = {"reason": RESTORE_REASON, "rid": restore_id}
            for statement in _QUARANTINE:
                conn.execute(statement, params)
            pending = [row[0] for row in conn.execute(_MARK_UNKNOWN, params).fetchall()]
            epoch = str(conn.execute("SELECT restore_epoch FROM system_control").fetchone()[0])  # type: ignore[index]
            conn.commit()
    except Exception:
        for path in written:  # убираем только записанное этим восстановлением и опустевшие каталоги
            path.unlink(missing_ok=True)
        if has_artifacts and artifact_root is not None and artifact_root.is_dir():
            for directory, _, _ in sorted(os.walk(artifact_root), key=lambda item: len(item[0]), reverse=True):
                if Path(directory) != artifact_root:
                    with contextlib.suppress(OSError):
                        os.rmdir(directory)
        with psycopg.connect(maintenance.conninfo(), autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(new_db)))
        raise

    return w.RestoreState(
        restore_id=str(restore_id),
        backup_id=manifest.backup_id,
        restore_epoch=epoch,
        state=w.RestoreStatus.reconciliation_pending if pending else w.RestoreStatus.verified_paused,
        reconciliation_operation_ids=[str(p) for p in pending],
    )
