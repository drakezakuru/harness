"""Бэкап и восстановление вместе с файлами артефактов: manifest, хэши, секреты не копируются, restore только в пустой каталог."""

import hashlib
import os
import tarfile
import uuid

import psycopg
import pytest
from test_backup_restore import conninfo_of, restored, rows, source  # noqa: F401

from swarmdeck.ops.backup import ARTIFACT_PREFIX, BackupError, create_backup, verify_archive
from swarmdeck.ops.restore import RestoreRefused, restore_backup

pytestmark = pytest.mark.pg


def put_blob(root, conninfo, data: bytes, *, classification="owner_private", state="available", digest=None):
    hex_digest = hashlib.sha256(data).hexdigest()
    scope = hashlib.sha256(f"{uuid.UUID(int=1)}:{classification}".encode()).hexdigest()
    key = f"blobs/{scope}/{hex_digest[:2]}/{hex_digest}"
    path = root.joinpath(*key.split("/"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    artifact_id = uuid.uuid4()
    with psycopg.connect(conninfo) as c:
        c.execute(
            "INSERT INTO artifacts (artifact_id, owner_id, created_by, content_digest, bytes, mime_type, classification, state, storage_key) "
            "VALUES (%s, %s, %s, %s, %s, 'text/plain', %s, 'staged', %s)",
            (artifact_id, uuid.UUID(int=1), uuid.UUID(int=1), digest or f"sha256:{hex_digest}", len(data), classification, key),
        )
        if state != "staged":
            c.execute("UPDATE artifacts SET state = %s WHERE artifact_id = %s", (state, artifact_id))
    return artifact_id, key, hex_digest


def test_artifacts_round_trip_with_manifest_and_secrets_stay_out(source, restored, tmp_path):  # noqa: F811
    target, pg_db, _ = source
    root = tmp_path / "store"
    keep_id, key, digest = put_blob(root, pg_db.sync_conninfo, b"synthetic artifact body")
    secret_id, secret_key, _ = put_blob(root, pg_db.sync_conninfo, b"synthetic secret-class body", classification="secret")
    put_blob(root, pg_db.sync_conninfo, b"still staged", state="staged")

    result = create_backup(target, tmp_path / "b", artifact_root=root)
    m = result.manifest
    refs = [f.entry_ref for f in m.files]
    assert ARTIFACT_PREFIX + key in refs and ARTIFACT_PREFIX + secret_key not in refs and len(refs) == 3  # дамп, числа строк, один артефакт
    assert [r.artifact_id for r in m.artifact_refs] == [str(keep_id)] and m.artifact_refs[0].content_digest == f"sha256:{digest}"
    assert m.secret_material_refs == [f"artifact:{secret_id}"]
    assert verify_archive(result.path).ok

    new_name, admin = restored
    new_root = tmp_path / "restored-store"
    state = restore_backup(result.path, admin=admin, new_db=new_name(), artifact_root=new_root)
    assert state.paused is True
    copied = new_root.joinpath(*key.split("/"))
    assert copied.read_bytes() == b"synthetic artifact body" and oct(copied.stat().st_mode & 0o777) == "0o600"
    assert oct(new_root.stat().st_mode & 0o777) == "0o700" and not new_root.joinpath(*secret_key.split("/")).exists()


def test_a_missing_or_altered_blob_fails_the_whole_backup(source, tmp_path):  # noqa: F811
    target, pg_db, _ = source
    root = tmp_path / "store"
    _, key, _ = put_blob(root, pg_db.sync_conninfo, b"body one")
    root.joinpath(*key.split("/")).write_bytes(b"tampered")
    with pytest.raises(BackupError, match="не совпадает"):
        create_backup(target, tmp_path / "b1", artifact_root=root)
    root.joinpath(*key.split("/")).unlink()
    with pytest.raises(BackupError, match="отсутствует"):
        create_backup(target, tmp_path / "b2", artifact_root=root)
    assert not list((tmp_path / "b2").glob("swarmdeck-backup-*"))


def test_restore_needs_an_empty_artifact_root_and_cleans_up_on_failure(source, restored, tmp_path):  # noqa: F811
    target, pg_db, _ = source
    root = tmp_path / "store"
    put_blob(root, pg_db.sync_conninfo, b"body two")
    archive = create_backup(target, tmp_path / "b", artifact_root=root).path
    new_name, admin = restored

    with pytest.raises(RestoreRefused, match="artifact_root_required"):
        restore_backup(archive, admin=admin, new_db=new_name())
    busy = tmp_path / "busy"
    busy.mkdir()
    (busy / "x").write_text("mine")
    with pytest.raises(RestoreRefused, match="artifact_root_not_empty"):
        restore_backup(archive, admin=admin, new_db=new_name(), artifact_root=busy)
    assert (busy / "x").read_text() == "mine"

    name = new_name()
    existing = conninfo_of(admin, "postgres")
    assert rows(existing, "SELECT count(*) FROM pg_database WHERE datname = %s", name)[0][0] == 0


def test_an_artifact_listed_in_the_manifest_but_missing_from_the_archive_is_invalid(source, tmp_path):  # noqa: F811
    target, pg_db, _ = source
    root = tmp_path / "store"
    put_blob(root, pg_db.sync_conninfo, b"body three")
    archive = create_backup(target, tmp_path / "b", artifact_root=root).path
    stripped = tmp_path / "stripped.tar.gz"
    with tarfile.open(archive) as src, tarfile.open(stripped, "w:gz") as dst:
        for member in src.getmembers():
            if not member.name.startswith(ARTIFACT_PREFIX):
                dst.addfile(member, src.extractfile(member))
    report = verify_archive(stripped)
    assert not report.ok and any("файла нет в архиве" in p and ARTIFACT_PREFIX in p for p in report.problems)
    assert os.path.exists(archive)


def test_restore_refuses_a_symlinked_artifact_root_and_cleans_only_its_own_files(source, restored, tmp_path, monkeypatch):  # noqa: F811
    from swarmdeck.ops import restore as restore_module

    target, pg_db, _ = source
    root = tmp_path / "store"
    put_blob(root, pg_db.sync_conninfo, b"body four")
    archive = create_backup(target, tmp_path / "b", artifact_root=root).path
    new_name, admin = restored

    outside = tmp_path / "outside"
    outside.mkdir()
    link = tmp_path / "link"
    link.symlink_to(outside)
    with pytest.raises(RestoreRefused, match="artifact_root_symlink"):
        restore_backup(archive, admin=admin, new_db=new_name(), artifact_root=link)
    assert list(outside.iterdir()) == []

    fresh = tmp_path / "fresh"

    def broken(*args, **kwargs):
        raise tarfile.ReadError("boom")

    real = restore_module._extract_artifacts

    def partial(archive_path, manifest, dest, written):
        real(archive_path, manifest, dest, written)
        broken()

    monkeypatch.setattr(restore_module, "_extract_artifacts", partial)
    with pytest.raises(tarfile.ReadError):
        restore_backup(archive, admin=admin, new_db=new_name(), artifact_root=fresh)
    assert list(fresh.rglob("*")) == [] and fresh.is_dir()
