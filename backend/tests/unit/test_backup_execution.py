import fcntl
import io
import os
import tarfile
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from swarmdeck.ops import backup


@pytest.fixture
def target(monkeypatch):
    def fake_run(args, env):
        if args[0] == "pg_dump":
            dump = next(arg.removeprefix("--file=") for arg in args if arg.startswith("--file="))
            Path(dump).write_bytes(b"synthetic dump")
        return SimpleNamespace(stdout=b"TABLE DATA")

    monkeypatch.setattr(backup.psycopg, "connect", lambda *a, **kw: nullcontext(SimpleNamespace()))
    monkeypatch.setattr(backup, "_scalar", lambda *a: 0)
    monkeypatch.setattr(backup, "_watermarks", lambda *a: ("0097", "1", "0", "0"))
    monkeypatch.setattr(backup, "row_counts", lambda *a: {"tasks": 2})
    monkeypatch.setattr(backup, "_tool", lambda name: name)
    monkeypatch.setattr(backup, "_run", fake_run)
    return backup.PgTarget.from_conninfo("host=/nonexistent dbname=x")


def test_verification_accepts_a_manifest_larger_than_eight_mib(tmp_path, target):
    original = backup.create_backup(target, tmp_path / "backups", keep=None).path
    padded = tmp_path / "large-manifest.tar.gz"
    member_size = 8 * 1024**2 + 1

    with tarfile.open(original, "r:gz") as source, tarfile.open(padded, "w:gz") as output:
        for member in source:
            entry = source.extractfile(member)
            if member.name == backup.MANIFEST_NAME:
                raw = entry.read()
                member.size = member_size
                entry = io.BytesIO(raw.ljust(member_size))
            output.addfile(member, entry)

    assert backup.MAX_MANIFEST_BYTES == 64 * 1024**2
    assert backup.verify_archive(padded).ok


def _assert_locked(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


def test_backup_contends_on_the_same_directory_inode(tmp_path, target):
    directory = tmp_path / "backups"
    directory.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(directory, target_is_directory=True)

    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(backup.BackupError, match="уже выполняется резервное копирование"):
            backup.create_backup(target, alias, keep=None)
        assert list(directory.iterdir()) == []
        assert backup.create_backup(target, tmp_path / "other", keep=None).path.is_file()
    finally:
        os.close(fd)

    assert backup.create_backup(target, alias, keep=None).path.is_file()


def test_lock_covers_verification_and_owner_retention(tmp_path, target, monkeypatch):
    directory = tmp_path / "backups"
    directory.mkdir()
    old_archive = directory / "swarmdeck-backup-20260101T000000000000Z-abcdef01.tar.gz"
    old_archive.touch()
    verify_archive = backup.verify_archive
    prune_backups = backup.prune_backups
    stages = []

    def verify_locked(path):
        _assert_locked(directory)
        assert list(directory.glob("*.tar.gz")) == [old_archive]
        stages.append("verify")
        return verify_archive(path)

    def prune_locked(path, now):
        _assert_locked(directory)
        assert len(list(directory.glob("*.tar.gz"))) == 2
        stages.append("prune")
        return prune_backups(path, now)

    monkeypatch.setattr(backup, "verify_archive", verify_locked)
    monkeypatch.setattr(backup, "prune_backups", prune_locked)
    result = backup.create_backup(target, directory, keep="policy", now=datetime(2026, 2, 1, tzinfo=UTC))

    assert stages == ["verify", "prune"]
    assert result.removed == (old_archive,)
    assert not old_archive.exists() and result.path.is_file()


def test_lock_released_after_failure(tmp_path, target):
    directory = tmp_path / "backups"

    def fail_after_snapshot():
        _assert_locked(directory)
        raise RuntimeError("synthetic backup failure")

    with pytest.raises(RuntimeError, match="synthetic backup failure"):
        backup.create_backup(target, directory, keep=None, after_snapshot=fail_after_snapshot)

    assert backup.create_backup(target, directory, keep=None).path.is_file()
