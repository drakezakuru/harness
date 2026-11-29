"""Локальные бэкапы PostgreSQL: согласованная точка, manifest backup-1, проверка хэшей, ротация.

Согласованность: снимок БД экспортируется (`pg_export_snapshot`) в открытой транзакции, а pg_dump
читает именно его — watermark в manifest и дамп описывают одну и ту же точку. Архив — один .tar.gz
с правами 0600; сам manifest секретных значений не содержит (только ссылки).
"""

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import zlib
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import ValidationError

from dontdo.guards import space
from dontdo.guards.base import GuardViolation
from swarmdeck import __version__
from swarmdeck.wire import c16_backup as w
from swarmdeck.wire.errors import error_from_guard
from swarmdeck.wire.types import format_time, new_id

ARCHIVE_PREFIX = "swarmdeck-backup-"
ARCHIVE_SUFFIX = ".tar.gz"
HOURLY_WINDOW = timedelta(hours=48)  # решение владельца 2026-10-22: последние 48 часов — все часовые копии
RETENTION = timedelta(days=30)  # старше 30 дней — удаляются; между 48 часами и 30 днями — по одной в сутки
_STAMP = re.compile(rf"^{re.escape(ARCHIVE_PREFIX)}(\d{{8}}T\d{{12}}Z)-[0-9a-f]{{8}}{re.escape(ARCHIVE_SUFFIX)}$")
MANIFEST_NAME = "manifest.json"
DUMP_REF = "db/swarmdeck.dump"
ROWCOUNTS_REF = "db/rowcounts.json"  # число строк каждой таблицы в точке снимка: основа проверки восстановления
CRYPTO_VERSION = "none-1"  # шифрования архива пока нет: secret material в слайсе 1 не копируется
CHUNK = 1024 * 1024


class BackupError(Exception):
    pass


@dataclass(frozen=True)
class PgTarget:
    parts: dict[str, str] = field(repr=False)  # в parts может быть пароль: ни в repr, ни в логи
    dbname: str

    def __repr__(self) -> str:
        return f"PgTarget(host={self.parts.get('host')!r}, dbname={self.dbname!r})"

    @classmethod
    def from_conninfo(cls, conninfo: str, dbname: str | None = None) -> PgTarget:
        parts = {k: str(v) for k, v in conninfo_to_dict(conninfo).items()}
        name = dbname or parts.pop("dbname", "postgres")
        parts.pop("dbname", None)
        return cls(parts, name)

    def with_db(self, dbname: str) -> PgTarget:
        return PgTarget(dict(self.parts), dbname)

    def conninfo(self) -> str:
        parts = {k: v for k, v in self.parts.items() if k != "dbname"}
        return make_conninfo(**parts, dbname=self.dbname)

    def env(self) -> dict[str, str]:
        env = dict(os.environ)
        for key, var in (("host", "PGHOST"), ("port", "PGPORT"), ("user", "PGUSER"), ("password", "PGPASSWORD"), ("options", "PGOPTIONS")):
            if key in self.parts:
                env[var] = self.parts[key]
        return env


def _tool(name: str) -> str:
    found = os.environ.get(f"SWARMDECK_{name.upper()}") or shutil.which(name)
    if not found:
        raise BackupError(f"не найден {name}")
    return found


def _run(cmd: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
    proc = subprocess.run(cmd, env=env, capture_output=True, check=False)
    if proc.returncode != 0:
        raise BackupError(f"{Path(cmd[0]).name} завершился с ошибкой: {proc.stderr[-400:].decode(errors='replace')}")
    return proc


def _sha256(stream) -> tuple[str, int]:
    digest, size = hashlib.sha256(), 0
    for chunk in iter(lambda: stream.read(CHUNK), b""):
        digest.update(chunk)
        size += len(chunk)
    return "sha256:" + digest.hexdigest(), size


def _file_entry(path: Path, ref: str, classification: w.Classification) -> w.BackupFile:
    with path.open("rb") as handle:
        digest, size = _sha256(handle)
    return w.BackupFile(entry_ref=ref, content_digest=digest, bytes=size, classification=classification)


def _scalar(conn: psycopg.Connection, sql: str) -> object:
    return conn.execute(sql).fetchone()[0]  # type: ignore[index]


def _watermarks(conn: psycopg.Connection) -> tuple[str, str, str, str]:
    """(schema_revision, consistency_epoch, operation_watermark, outbox_watermark) в одной точке."""
    revision = str(_scalar(conn, "SELECT version_num FROM alembic_version"))
    epoch = str(_scalar(conn, "SELECT restore_epoch FROM system_control"))
    operations = str(_scalar(conn, "SELECT pg_snapshot_xmax(pg_current_snapshot())::text"))
    feed = "0"
    if _scalar(conn, "SELECT to_regclass('public.feed_counters') IS NOT NULL"):
        feed = str(_scalar(conn, "SELECT COALESCE(sum(last_seq), 0) FROM feed_counters"))
    return revision, epoch, operations, feed


_BLOB_KEY = re.compile(r"blobs/[0-9a-f]{64}/[0-9a-f]{2}/[0-9a-f]{64}")
ARTIFACT_PREFIX = "artifacts/"
MAX_MEMBERS = 200_000
MAX_MANIFEST_BYTES = 64 * 1024 * 1024
MAX_MEMBER_BYTES = 32 * 1024**3


def _artifact_members(
    conn: psycopg.Connection, root: Path
) -> tuple[list[tuple[Path, str, w.Classification]], list[w.ArtifactRef], list[str]]:
    """Файлы артефактов той же согласованной точки, что и дамп. Blob адресуется содержимым и не меняется, поэтому копия после
    дампа совпадает с тем, что видит снимок. Секретные артефакты не копируются (шифрования архива пока нет); пропажа или порча
    blob — отказ всего бэкапа, а не тихая неполная копия."""
    rows = conn.execute(
        "SELECT artifact_id, content_digest, storage_key, classification FROM artifacts "
        "WHERE state IN ('available', 'quarantined') ORDER BY created_at, artifact_id"
    ).fetchall()
    files: list[tuple[Path, str, w.Classification]] = []
    refs: list[w.ArtifactRef] = []
    secret_refs: list[str] = []
    for artifact_id, digest, key, classification in rows:
        if classification == "secret":
            secret_refs.append(f"artifact:{artifact_id}")
            continue
        if not _BLOB_KEY.fullmatch(key):
            raise BackupError("артефакт с недопустимым ключом хранения")
        path = root.joinpath(*key.split("/"))
        try:
            info = path.lstat()
        except OSError:
            raise BackupError(f"файл артефакта {artifact_id} отсутствует") from None
        if not stat.S_ISREG(info.st_mode):
            raise BackupError(f"артефакт {artifact_id}: не обычный файл")
        if _file_entry(path, key, w.Classification.owner_private).content_digest != digest:
            raise BackupError(f"артефакт {artifact_id}: содержимое не совпадает с записью")
        files.append((path, ARTIFACT_PREFIX + key, w.Classification.owner_private))
        refs.append(w.ArtifactRef(artifact_id=str(artifact_id), content_digest=digest))
    return files, refs, secret_refs


def row_counts(conn: psycopg.Connection) -> dict[str, int]:
    """Число строк каждой таблицы схемы public в точке снимка (идентификаторы берутся из каталога, не извне)."""
    names = [
        row[0] for row in conn.execute(
            "SELECT relname FROM pg_class WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace ORDER BY relname"
        ).fetchall()
    ]
    return {name: int(conn.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(name))).fetchone()[0]) for name in names}  # type: ignore[index]


def read_rowcounts(archive: Path) -> dict[str, int] | None:
    """Числа строк из архива. `None` — файла нет (архив старого формата); файл есть, но испорчен — `BackupError`: сверка не должна
    молча пропускаться из-за повреждения."""
    with tarfile.open(archive, "r:gz") as tar:
        try:
            member = tar.getmember(ROWCOUNTS_REF)
        except KeyError:
            return None
        if not member.isfile() or member.size > MAX_MANIFEST_BYTES:
            raise BackupError("числа строк в архиве повреждены")
        try:
            data = json.loads(tar.extractfile(member).read())  # type: ignore[union-attr]
        except ValueError:
            raise BackupError("числа строк в архиве повреждены") from None
    tables = data.get("tables") if isinstance(data, dict) else None
    if not isinstance(tables, dict) or not tables or not all(isinstance(k, str) and type(v) is int and v >= 0 for k, v in tables.items()):
        raise BackupError("числа строк в архиве повреждены")
    return dict(tables)


def _write_archive(path: Path, manifest: w.BackupManifest, members: Sequence[tuple[Path, str]]) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as raw, tarfile.open(fileobj=raw, mode="w:gz") as tar:
        manifest_bytes = manifest.model_dump_json(indent=2).encode()
        info = tarfile.TarInfo(MANIFEST_NAME)
        info.size, info.mode = len(manifest_bytes), 0o600
        tar.addfile(info, fileobj=io.BytesIO(manifest_bytes))
        for source, ref in members:
            info = tar.gettarinfo(str(source), arcname=ref)
            info.mode, info.uid, info.gid, info.uname, info.gname = 0o600, 0, 0, "", ""
            with source.open("rb") as handle:
                tar.addfile(info, fileobj=handle)


@dataclass(frozen=True)
class VerifyReport:
    ok: bool
    problems: tuple[str, ...]
    manifest: w.BackupManifest | None


def verify_archive(path: Path) -> VerifyReport:
    """Хэши и ссылки manifest, безопасные имена, читаемость дампа (`pg_restore --list`)."""
    problems: list[str] = []
    manifest: w.BackupManifest | None = None
    try:
        with tarfile.open(path, "r:gz") as tar:
            members = tar.getmembers()
            if len(members) > MAX_MEMBERS:
                raise BackupError("слишком много файлов в архиве")
            if any(m.size > MAX_MEMBER_BYTES or (m.name == MANIFEST_NAME and m.size > MAX_MANIFEST_BYTES) for m in members):
                raise BackupError("файл в архиве слишком большой")
            names = [m.name for m in members]
            for member in members:
                parts = Path(member.name).parts
                if not member.isfile():
                    problems.append(f"{member.name}: не обычный файл")
                if member.name.startswith("/") or ".." in parts:
                    problems.append(f"{member.name}: небезопасный путь")
            if len(set(names)) != len(names):
                problems.append("повторяющиеся имена в архиве")
            manifest = w.BackupManifest.model_validate_json(tar.extractfile(MANIFEST_NAME).read())  # type: ignore[union-attr]
            refs = [f.entry_ref for f in manifest.files]
            if len(set(refs)) != len(refs):
                problems.append("повторяющиеся записи в manifest")
            declared = {f.entry_ref: f for f in manifest.files}
            for ref, entry in declared.items():
                member = next((m for m in members if m.name == ref and m.isfile()), None)
                if member is None:
                    problems.append(f"{ref}: файла нет в архиве")
                    continue
                digest, size = _sha256(tar.extractfile(member))  # type: ignore[arg-type]
                if digest != entry.content_digest or size != entry.bytes:
                    problems.append(f"{ref}: хэш или размер не совпали")
            blob_digests = {f.content_digest for f in manifest.files if f.entry_ref.startswith(ARTIFACT_PREFIX)}
            for ref in manifest.artifact_refs:
                if ref.content_digest not in blob_digests:
                    problems.append(f"артефакт {ref.artifact_id}: файла нет в архиве")
            for extra in set(names) - set(declared) - {MANIFEST_NAME}:
                problems.append(f"{extra}: файла нет в manifest")
            if DUMP_REF in declared and not problems:
                with tempfile.TemporaryDirectory(prefix="swd-verify-") as tmp:
                    tar.extract(DUMP_REF, tmp, filter="data")
                    listing = _run([_tool("pg_restore"), "--list", str(Path(tmp) / DUMP_REF)], dict(os.environ))
                    if b"TABLE DATA" not in listing.stdout:
                        problems.append("дамп читается, но данных таблиц в нём нет")
            elif DUMP_REF not in declared:
                problems.append("в manifest нет дампа БД")
    except (tarfile.TarError, OSError, EOFError, zlib.error, KeyError, ValueError, ValidationError, BackupError, AttributeError) as exc:
        problems.append(f"архив не читается: {type(exc).__name__}")
    state = w.VerificationState.verified if not problems else w.VerificationState.failed
    return VerifyReport(
        not problems, tuple(problems), manifest.model_copy(update={"verification_state": state}) if manifest else None
    )


_VERIFIED: dict[tuple[str, int, int], bool] = {}  # (имя, размер, mtime) → прошёл проверку: архив неизменяем, повторять не нужно


def _is_sound(path: Path, verify: Callable[[Path], VerifyReport]) -> bool:
    stat = path.stat()
    key = (path.name, stat.st_size, stat.st_mtime_ns)
    if key not in _VERIFIED:
        _VERIFIED[key] = verify(path).ok
    return _VERIFIED[key]


def rotate_backups(dest_dir: Path, keep: int = 7, *, verify: Callable[[Path], VerifyReport] = verify_archive) -> tuple[Path, ...]:
    """Оставляет `keep` новейших ПРОВЕРЕННЫХ архивов. Повреждённый архив копией не считается, но и не удаляется,
    пока новее него не накопится `keep` исправных (иначе он вытеснил бы рабочую копию). Вызывать после проверки нового."""
    archives = sorted(
        (
            p for p in Path(dest_dir).iterdir()
            if p.name.startswith(ARCHIVE_PREFIX) and p.name.endswith(ARCHIVE_SUFFIX) and p.is_file() and not p.is_symlink()
        ),
        reverse=True,
    )
    sound = 0
    stale: list[Path] = []
    for path in archives:
        if sound >= keep:
            stale.append(path)
        elif _is_sound(path, verify):
            sound += 1
    for path in stale:
        path.unlink()
    return tuple(sorted(stale))


def _stamp_of(name: str) -> datetime | None:
    """Момент съёмки из имени `swarmdeck-backup-<stamp>-<id>.tar.gz`; любое другое имя (в т. ч. ручной дамп) → None."""
    match = _STAMP.match(name)
    if match is None:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y%m%dT%H%M%S%fZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def plan_prune(
    names: Sequence[str], now: datetime, *, hourly_window: timedelta = HOURLY_WINDOW, retention: timedelta = RETENTION
) -> tuple[str, ...]:
    """Какие из `names` удалить по правилу владельца. Чистая функция: файлов не касается.

    Моложе `hourly_window` — все копии. Старше окна — одна на сутки UTC (самая поздняя этой даты). Старше `retention` — удалить.
    Имя не по маске `swarmdeck-backup-<stamp>-<id>.tar.gz` (ручные дампы `pre-*`, `swarmdeck-pre-*`) в план не попадает никогда.
    """
    dated = sorted(((stamp, name) for name in names if (stamp := _stamp_of(name)) is not None), key=lambda item: item[0])
    drop: list[str] = []
    latest_of_day: dict[object, str] = {}
    for stamp, name in dated:
        age = now - stamp
        if age < hourly_window:
            continue
        if age >= retention:
            drop.append(name)
            continue
        day = stamp.date()
        if day in latest_of_day:
            drop.append(latest_of_day[day])  # более ранняя копия суток уступает более поздней
        latest_of_day[day] = name
    return tuple(sorted(drop))


def prune_backups(dest_dir: Path, now: datetime | None = None, *, hourly_window: timedelta = HOURLY_WINDOW, retention: timedelta = RETENTION) -> tuple[Path, ...]:
    """Применяет правило владельца к каталогу копий. Удаляет только обычные файлы по маске `swarmdeck-backup-*.tar.gz`
    (симлинки и чужие имена не трогает). Вызывать только после успешной и проверенной новой копии."""
    directory = Path(dest_dir)
    files = {p.name: p for p in directory.iterdir() if p.is_file() and not p.is_symlink()}
    doomed = plan_prune(list(files), now or datetime.now(UTC), hourly_window=hourly_window, retention=retention)
    for name in doomed:
        files[name].unlink()
    return tuple(files[name] for name in doomed)


@dataclass(frozen=True)
class BackupResult:
    path: Path
    manifest: w.BackupManifest
    removed: tuple[Path, ...]


@contextmanager
def _backup_lock(dest: Path) -> Iterator[None]:
    # Открытия одного каталога через разные пути блокируют один inode.
    fd = os.open(dest, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BackupError("в этом каталоге уже выполняется резервное копирование") from exc
        yield
    finally:
        os.close(fd)


def create_backup(
    target: PgTarget,
    dest_dir: Path,
    *,
    release_digest: str | None = None,
    extra_files: Sequence[tuple[Path, str, w.Classification]] = (),
    artifact_root: Path | None = None,
    keep: int | Literal["policy"] | None = 7,
    now: datetime | None = None,
    stat: Callable[..., space.FsStat] = space.statvfs,
    after_snapshot: Callable[[], None] | None = None,
) -> BackupResult:
    """Создать проверенный архив. `keep` задаёт число копий, политику владельца или `None` для работы без ротации."""
    if any(classification is w.Classification.secret for _, _, classification in extra_files):
        # архив не шифруется (`CRYPTO_VERSION = none-1`): секретный файл в него не кладётся ни при каких условиях
        raise BackupError("секретный файл нельзя добавить в незашифрованный архив")
    dest = Path(dest_dir)
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(dest, 0o700)
    with _backup_lock(dest):
        with psycopg.connect(target.conninfo(), autocommit=True) as probe:
            db_bytes = int(_scalar(probe, "SELECT pg_database_size(current_database())"))  # type: ignore[arg-type]
        need = db_bytes * 2 + sum(p.stat().st_size for p, _, _ in extra_files) + CHUNK
        if artifact_root is not None:
            need += sum(p.stat().st_size for p in Path(artifact_root).rglob('*') if p.is_file() and not p.is_symlink())
        try:
            space.require_free_space(dest, need_bytes=need, need_inodes=64, stat=stat)
        except GuardViolation as violation:
            raise error_from_guard(violation) from violation

        backup_id = new_id()
        stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%S%fZ")
        staging = dest / f".staging-{backup_id}"
        staging.mkdir(mode=0o700)
        try:
            dump = staging / "swarmdeck.dump"
            with psycopg.connect(target.conninfo()) as snapshot_conn:
                snapshot_conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
                snapshot_conn.read_only = True
                snapshot = str(_scalar(snapshot_conn, "SELECT pg_export_snapshot()"))
                revision, epoch, operations, outbox = _watermarks(snapshot_conn)
                counts = row_counts(snapshot_conn)
                artifact_files, artifact_refs, secret_refs = (
                    _artifact_members(snapshot_conn, Path(artifact_root)) if artifact_root is not None else ([], [], [])
                )
                if after_snapshot is not None:
                    after_snapshot()
                _run(
                    [_tool("pg_dump"), "--format=custom", "--no-owner", f"--snapshot={snapshot}",
                     f"--file={dump}", f"--dbname={target.dbname}"],
                    target.env(),
                )
            rowcounts = staging / "rowcounts.json"
            rowcounts.write_text(json.dumps({"schema_revision": revision, "tables": counts}, sort_keys=True))
            files = [_file_entry(dump, DUMP_REF, w.Classification.owner_private), _file_entry(rowcounts, ROWCOUNTS_REF, w.Classification.owner_private)]
            members = [(dump, DUMP_REF), (rowcounts, ROWCOUNTS_REF)]
            for source, ref, classification in [*extra_files, *artifact_files]:
                files.append(_file_entry(source, ref, classification))
                members.append((source, ref))
            manifest = w.BackupManifest(
                backup_id=backup_id,
                release_digest=release_digest or "sha256:" + hashlib.sha256(f"swarmdeck-dev-{__version__}".encode()).hexdigest(),
                schema_revision=revision,
                crypto_version=CRYPTO_VERSION,
                consistency_epoch=epoch,
                created_at=format_time(now or datetime.now(UTC)),
                operation_watermark=operations,
                outbox_watermark=outbox,
                files=files,
                artifact_refs=artifact_refs,
                secret_material_refs=secret_refs,
                verification_state=w.VerificationState.staged,
            )
            archive = staging / "archive.tar.gz"
            _write_archive(archive, manifest, members)
            report = verify_archive(archive)
            if not report.ok or report.manifest is None:
                raise BackupError("архив не прошёл проверку: " + "; ".join(report.problems))
            final = dest / f"{ARCHIVE_PREFIX}{stamp}-{backup_id[:8]}{ARCHIVE_SUFFIX}"
            os.replace(archive, final)
            if keep == "policy":
                removed = prune_backups(dest, now)
            else:
                removed = rotate_backups(dest, keep) if keep is not None else ()
            return BackupResult(final, report.manifest, removed)
        finally:
            shutil.rmtree(staging, ignore_errors=True)


__all__ = [
    "ARTIFACT_PREFIX", "ROWCOUNTS_REF", "BackupError", "BackupResult", "PgTarget", "VerifyReport", "create_backup",
    "read_rowcounts", "plan_prune", "prune_backups", "rotate_backups", "row_counts", "verify_archive",
]
