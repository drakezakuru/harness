"""Проверка восстановления (К12): временная БД, сверка строк по числам из архива, удаление временной БД, недельный job (PostgreSQL)."""

import io
import json
import tarfile
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest
from test_backup_artifacts import put_blob
from test_backup_restore import restored, rows, source  # noqa: F401

from swarmdeck.ops import backup as backup_module
from swarmdeck.ops.backup import ROWCOUNTS_REF, BackupError, PgTarget, create_backup, read_rowcounts
from swarmdeck.ops.restore_check import check_restore
from swarmdeck.services import jobs

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=92)


def database_exists(admin, name):
    with psycopg.connect(admin.with_db("postgres").conninfo(), autocommit=True) as conn:
        return conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone() is not None


def test_a_good_backup_restores_with_matching_row_counts_and_the_temp_database_is_dropped(source, restored, tmp_path):  # noqa: F811
    target, _, ids = source
    archive = create_backup(target, tmp_path / "b").path
    counts = read_rowcounts(archive)
    assert counts["tasks"] == 3 and counts["external_operations"] == 1 and len(counts) > 20
    new_name, admin = restored
    name = new_name()
    result = check_restore(archive, admin=admin, new_db=name)
    assert result.ok and result.mismatches == () and result.tables == len(counts) and result.note is None
    assert not database_exists(admin, name)  # временная БД удалена


def test_an_archive_with_artifacts_passes_the_check_without_leaving_files_behind(source, restored, tmp_path):  # noqa: F811
    """Раньше проверка не передавала каталог артефактов, и restore отказывал на любом архиве с артефактами."""
    target, pg_db, _ = source
    root = tmp_path / "store"
    put_blob(root, pg_db.sync_conninfo, b"synthetic artifact body")
    archive = create_backup(target, tmp_path / "b", artifact_root=root).path
    new_name, admin = restored
    name = new_name()
    leftovers_before = {p.name for p in Path(tempfile.gettempdir()).glob("swd-restore-check-*")}
    result = check_restore(archive, admin=admin, new_db=name)
    assert result.ok, result
    assert not database_exists(admin, name)
    after = {p.name for p in Path(tempfile.gettempdir()).glob("swd-restore-check-*")}
    assert after == leftovers_before  # временный каталог удалён


def test_a_difference_between_the_archive_and_the_restored_data_is_reported(source, restored, tmp_path, monkeypatch):  # noqa: F811
    target, _, _ = source
    real = backup_module.row_counts

    def inflated(conn):
        counts = real(conn)
        counts["tasks"] += 5
        return counts

    monkeypatch.setattr(backup_module, "row_counts", inflated)
    archive = create_backup(target, tmp_path / "b").path
    new_name, admin = restored
    name = new_name()
    result = check_restore(archive, admin=admin, new_db=name)
    assert not result.ok and result.mismatches == ("tasks: в архиве 8, после восстановления 3",)
    assert not database_exists(admin, name)


def test_a_tampered_archive_is_reported_without_creating_a_database(source, restored, tmp_path):  # noqa: F811
    target, _, _ = source
    archive = create_backup(target, tmp_path / "b").path
    new_name, admin = restored
    name = new_name()
    broken = tmp_path / "broken.tar.gz"
    data = archive.read_bytes()
    broken.write_bytes(data[: len(data) // 2])
    result = check_restore(broken, admin=admin, new_db=name)
    assert not result.ok and result.note and not database_exists(admin, name)
    flipped = tmp_path / "flipped.tar.gz"
    middle = len(data) // 2
    flipped.write_bytes(data[:middle] + bytes(b ^ 0xFF for b in data[middle : middle + 64]) + data[middle + 64 :])
    again = check_restore(flipped, admin=admin, new_db=name)
    assert not again.ok and not database_exists(admin, name)


def test_a_preexisting_database_with_the_temp_name_is_never_dropped(source, restored, tmp_path):  # noqa: F811
    target, _, _ = source
    archive = create_backup(target, tmp_path / "b").path
    new_name, admin = restored
    name = new_name()
    with psycopg.connect(admin.with_db("postgres").conninfo(), autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    try:
        result = check_restore(archive, admin=admin, new_db=name)
        assert not result.ok and "чужую базу не трогаем" in result.note
        assert database_exists(admin, name)  # чужая БД на месте
    finally:
        with psycopg.connect(admin.with_db("postgres").conninfo(), autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def test_a_damaged_or_incomplete_rowcounts_file_fails_the_check_instead_of_skipping_it(source, restored, tmp_path, monkeypatch):  # noqa: F811
    target, _, _ = source
    new_name, admin = restored
    real = backup_module.row_counts
    monkeypatch.setattr(backup_module, "row_counts", lambda conn: {k: v for k, v in real(conn).items() if k != "tasks"})  # в архиве нет одной таблицы
    archive = create_backup(target, tmp_path / "b").path
    result = check_restore(archive, admin=admin, new_db=new_name())
    assert not result.ok and any("tasks: есть после восстановления" in m for m in result.mismatches)


def test_rowcounts_of_an_old_archive_are_absent_and_garbage_is_ignored(tmp_path):
    def archive_with(content):
        path = tmp_path / f"a-{uuid.uuid4().hex[:6]}.tar.gz"
        with tarfile.open(path, "w:gz") as tar:
            if content is not None:
                info = tarfile.TarInfo(ROWCOUNTS_REF)
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
        return path

    assert read_rowcounts(archive_with(None)) is None  # нет файла — старый формат
    for garbage in (b'{"tables": {"tasks": -1}}', b'{"tables": [1]}', b'{"tables": {}}', b'{"tables": {"tasks": true}}', b"not json", b"[]"):
        with pytest.raises(BackupError):
            read_rowcounts(archive_with(garbage))  # испорченный файл — отказ, а не пропуск сверки
    assert read_rowcounts(archive_with(json.dumps({"tables": {"tasks": 2}}).encode())) == {"tasks": 2}


async def test_the_weekly_job_restores_the_newest_backup_and_fails_loudly_when_there_is_none(source, restored, sessionmaker, tmp_path):  # noqa: F811
    target, _, _ = source
    new_name, admin = restored
    directory = tmp_path / "b"
    directory.mkdir()
    registry = jobs.build_registry(sessionmaker, OWNER, restore_test=jobs.RestoreTestConfig(admin, directory))
    assert "restore_test" not in jobs.build_registry(sessionmaker, OWNER)
    with pytest.raises(jobs.RestoreCheckFailed):
        await registry["restore_test"].handler(None, datetime.now(UTC))
    create_backup(target, directory)
    summary = await registry["restore_test"].handler(None, datetime.now(UTC))
    assert "расхождений 0" in summary and "swarmdeck-backup-" in summary
    with psycopg.connect(admin.with_db("postgres").conninfo(), autocommit=True) as conn:
        left = conn.execute("SELECT count(*) FROM pg_database WHERE datname LIKE 'swd_restore_test_%'").fetchone()[0]
    assert left == 0


def test_a_target_never_shows_its_password_in_repr():
    secret = "synthetic-" + uuid.uuid4().hex  # на лету: литерал с паролем в репозитории запрещён сторожем секретов
    target = PgTarget({"host": "db.internal", "user": "bk", "password": secret}, "x")
    assert secret not in repr(target) and "db.internal" in repr(target) and secret not in str(target)


def test_a_database_that_appears_between_the_check_and_the_creation_is_never_dropped(source, restored, tmp_path, monkeypatch):  # noqa: F811
    target, _, _ = source
    archive = create_backup(target, tmp_path / "b").path
    new_name, admin = restored
    name = new_name()
    with psycopg.connect(admin.with_db("postgres").conninfo(), autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')  # чужая база: появилась после проверок и до CREATE
    real_connect = psycopg.connect

    class Blind:
        """Запрос к pg_database ничего не находит (как будто базы ещё нет), остальное — как есть: так воспроизводится гонка."""

        def __init__(self, conn):
            self._conn = conn

        def __enter__(self):
            self._conn.__enter__()
            return self

        def __exit__(self, *exc):
            return self._conn.__exit__(*exc)

        def execute(self, query, *args, **kw):
            if isinstance(query, str) and "FROM pg_database" in query:
                return self._conn.execute("SELECT 1 WHERE false")
            return self._conn.execute(query, *args, **kw)

    try:
        with monkeypatch.context() as patched:
            patched.setattr("swarmdeck.ops.restore_check._exists", lambda admin, name: False)
            patched.setattr("psycopg.connect", lambda *a, **kw: Blind(real_connect(*a, **kw)))
            result = check_restore(archive, admin=admin, new_db=name)
        assert result.ok is False and "target_exists" in result.mismatches
        assert database_exists(admin, name)  # чужую базу не тронули
    finally:
        with psycopg.connect(admin.with_db("postgres").conninfo(), autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
