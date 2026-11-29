"""Откат файлов (домен `files`): снимок и восстановление в пределах allowlist, отказ на ссылках, подмене, переполнении."""

import hashlib
import os
import uuid

import pytest

from swarmdeck.services import rollback
from swarmdeck.services.rollback import FilesDomainHandler, RollbackContext
from swarmdeck.wire.errors import SwarmError


@pytest.fixture
def area(tmp_path):
    root, snaps = tmp_path / "work", tmp_path / "snaps"
    root.mkdir()
    snaps.mkdir(mode=0o700)
    (root / "notes").mkdir()
    (root / "notes" / "a.txt").write_text("один", encoding="utf-8")
    (root / "notes" / "b.txt").write_text("два", encoding="utf-8")
    return root, snaps


ALLOWED = ("notes/a.txt", "notes/b.txt", "notes/new.txt", "notes/link", "notes/dir")  # allowlist — точные относительные пути


def context(area, paths=("notes/a.txt", "notes/b.txt", "notes/new.txt"), allowlist=ALLOWED, point=None):
    root, snaps = area
    return RollbackContext(point_id=point or uuid.uuid4(), workspace_root=root, snapshot_root=snaps, paths=tuple(paths), allowlist=allowlist)


async def test_capture_then_revert_restores_changed_deleted_and_removes_created_files(area):
    root, snaps = area
    ctx = context(area)
    handler = FilesDomainHandler()
    captured = await handler.capture(None, ctx)
    entries = {e["path"]: e for e in captured.manifest["entries"]}
    assert entries["notes/a.txt"]["digest"] == "sha256:" + hashlib.sha256("один".encode()).hexdigest() and entries["notes/new.txt"] == {"path": "notes/new.txt", "exists": False}
    assert captured.bytes == len("один".encode()) + len("два".encode()) and captured.file_snapshot_ref == f"snap://{ctx.point_id}"
    (root / "notes" / "a.txt").write_text("изменено", encoding="utf-8")
    (root / "notes" / "b.txt").unlink()
    (root / "notes" / "new.txt").write_text("создан после точки", encoding="utf-8")
    result = await handler.revert(None, ctx, captured.manifest)
    assert result.reverted is True
    assert (root / "notes" / "a.txt").read_text(encoding="utf-8") == "один" and (root / "notes" / "b.txt").read_text(encoding="utf-8") == "два"
    assert not (root / "notes" / "new.txt").exists()
    assert os.stat(root / "notes" / "a.txt").st_mode & 0o777 == entries["notes/a.txt"]["mode"]


async def test_capture_refuses_paths_outside_the_allowlist_and_missing_scope(area):
    handler = FilesDomainHandler()
    for bad in (("../outside.txt",), ("other/a.txt",), ("/etc/passwd",)):
        with pytest.raises(SwarmError):
            await handler.capture(None, context(area, paths=bad))
    with pytest.raises(OSError, match="scope unavailable"):
        await handler.capture(None, RollbackContext(point_id=uuid.uuid4(), workspace_root=None, snapshot_root=None, paths=(), allowlist=()))
    assert list(area[1].iterdir()) == []  # неудачный снимок ничего не оставляет


async def test_capture_refuses_a_symlink_a_directory_and_an_oversized_file(area, monkeypatch):
    root, snaps = area
    (root / "notes" / "link").symlink_to(root / "notes" / "a.txt")
    (root / "notes" / "dir").mkdir()
    handler = FilesDomainHandler()
    with pytest.raises(SwarmError):  # ссылку отвергает гард путей ещё до чтения
        await handler.capture(None, context(area, paths=("notes/link",)))
    opened_before = len(os.listdir("/proc/self/fd"))  # Linux: тесты идут на VPS
    with pytest.raises(OSError, match="non-regular file"):
        await handler.capture(None, context(area, paths=("notes/dir",)))
    assert len(os.listdir("/proc/self/fd")) <= opened_before  # дескриптор каталога не утёк
    monkeypatch.setattr(rollback, "FILE_SNAPSHOT_LIMIT", 2)
    with pytest.raises(OSError, match="snapshot too large"):
        await handler.capture(None, context(area, paths=("notes/a.txt",)))
    monkeypatch.undo()
    monkeypatch.setattr(rollback, "TOTAL_SNAPSHOT_LIMIT", 8)
    with pytest.raises(OSError, match="snapshot too large"):
        await handler.capture(None, context(area, paths=("notes/a.txt", "notes/b.txt")))
    assert list(snaps.iterdir()) == []


async def test_a_second_capture_for_the_same_point_does_not_overwrite_the_first(area):
    ctx = context(area)
    await FilesDomainHandler().capture(None, ctx)
    with pytest.raises(OSError, match="snapshot already exists"):
        await FilesDomainHandler().capture(None, ctx)


async def reverted(area, ctx, manifest):
    return await FilesDomainHandler().revert(None, ctx, manifest)


async def test_revert_reports_why_it_did_nothing_instead_of_touching_files(area):
    root, snaps = area
    ctx = context(area)
    captured = await FilesDomainHandler().capture(None, ctx)
    manifest = captured.manifest
    snapshot_dir = snaps / str(ctx.point_id)
    key = next(e["key"] for e in manifest["entries"] if e.get("key"))
    (root / "notes" / "a.txt").write_text("после", encoding="utf-8")

    assert (await reverted(area, ctx, {"entries": "не список"})).skipped_reason == "manifest_invalid"
    assert (await reverted(area, ctx, {"entries": [{"path": "notes/a.txt"}, 5]})).skipped_reason == "manifest_invalid"
    assert (await reverted(area, ctx, {"entries": [{"path": "../escape.txt", "exists": False}]})).skipped_reason == "outside_allowlist"
    bad_key = {"entries": [{"path": "notes/a.txt", "exists": True, "key": "../../etc", "digest": "sha256:" + "0" * 64, "bytes": 1}]}
    assert (await reverted(area, ctx, bad_key)).skipped_reason == "manifest_invalid"
    unmatched = RollbackContext(point_id=uuid.uuid4(), workspace_root=root, snapshot_root=snaps, paths=ctx.paths, allowlist=ctx.allowlist)
    assert (await reverted(area, unmatched, manifest)).skipped_reason == "snapshot_unsafe"  # каталога снимка этой точки нет

    (snapshot_dir / key).write_bytes(b"\xd0\xbf\xd0\xbe\xd0\xb4\xd0\xbc\xd0\xb5\xd0\xbd\xd0\xb0")  # снимок подменили
    assert (await reverted(area, ctx, manifest)).skipped_reason == "snapshot_digest_mismatch"
    (snapshot_dir / key).unlink()
    assert (await reverted(area, ctx, manifest)).skipped_reason == "snapshot_missing"
    assert (root / "notes" / "a.txt").read_text(encoding="utf-8") == "после"  # ничего не восстановлено

    assert (await FilesDomainHandler().revert(None, RollbackContext(point_id=ctx.point_id, workspace_root=None, snapshot_root=None, paths=(), allowlist=()), manifest)).skipped_reason == "scope_unavailable"


async def test_revert_refuses_a_symlink_planted_where_a_file_must_be_restored_or_removed(area):
    root, snaps = area
    ctx = context(area)
    captured = await FilesDomainHandler().capture(None, ctx)
    outside = root.parent / "victim.txt"
    outside.write_text("чужое", encoding="utf-8")
    (root / "notes" / "a.txt").unlink()
    (root / "notes" / "a.txt").symlink_to(outside)  # на месте восстанавливаемого файла — ссылка
    assert (await reverted(area, ctx, captured.manifest)).skipped_reason == "outside_allowlist"  # гард путей видит ссылку раньше записи
    assert outside.read_text(encoding="utf-8") == "чужое"
    (root / "notes" / "a.txt").unlink()
    (root / "notes" / "a.txt").write_text("один", encoding="utf-8")
    (root / "notes" / "new.txt").symlink_to(outside)  # создан после точки как ссылка: удалять нельзя
    assert (await reverted(area, ctx, captured.manifest)).skipped_reason == "outside_allowlist"
    assert outside.exists() and (root / "notes" / "new.txt").is_symlink()  # ссылка не удалена и не пройдена


async def test_revert_refuses_malformed_manifest_entries_without_touching_files(area):
    root, _ = area
    ctx = context(area)
    handler = FilesDomainHandler()
    captured = await handler.capture(None, ctx)
    good = next(e for e in captured.manifest["entries"] if e["path"] == "notes/a.txt")
    (root / "notes" / "a.txt").write_text("после", encoding="utf-8")
    for broken in (
        {**good, "key": "file-1"},
        {**good, "key": 5},
        {**good, "digest": None},
        {**good, "bytes": "3"},
        {**good, "bytes": -1},
    ):
        result = await handler.revert(None, ctx, {"entries": [broken]})
        assert (result.reverted, result.skipped_reason) == (False, "manifest_invalid")
    mixed = await handler.revert(None, ctx, {"entries": [good, "не запись"]})
    assert (mixed.reverted, mixed.skipped_reason) == (False, "manifest_invalid")
    assert (root / "notes" / "a.txt").read_text(encoding="utf-8") == "после"


async def test_revert_reports_insufficient_space_and_leaves_files_alone(area, monkeypatch):
    root, _ = area
    ctx = context(area)
    handler = FilesDomainHandler()
    captured = await handler.capture(None, ctx)
    (root / "notes" / "a.txt").write_text("после", encoding="utf-8")

    def full(*_args, **_kwargs):
        raise SwarmError(rollback.ErrorCode.validation_error)

    monkeypatch.setattr(rollback, "_check_capacity", full)
    result = await handler.revert(None, ctx, captured.manifest)
    assert (result.reverted, result.skipped_reason) == (False, "insufficient_space")
    assert (root / "notes" / "a.txt").read_text(encoding="utf-8") == "после"


async def test_revert_reports_apply_failed_and_removes_the_temporary_file(area, monkeypatch):
    root, _ = area
    ctx = context(area)
    handler = FilesDomainHandler()
    captured = await handler.capture(None, ctx)
    (root / "notes" / "a.txt").write_text("после", encoding="utf-8")

    def broken(*_args):
        raise OSError("диск")

    monkeypatch.setattr(os, "replace", broken)
    result = await handler.revert(None, ctx, captured.manifest)
    assert (result.reverted, result.skipped_reason) == (False, "apply_failed")
    assert (root / "notes" / "a.txt").read_text(encoding="utf-8") == "после"
    assert not [p for p in (root / "notes").iterdir() if p.name.startswith(".swarmdeck-restore-")]


async def test_a_directory_where_a_created_file_should_be_removed_is_path_unsafe(area):
    root, _ = area
    ctx = context(area)
    handler = FilesDomainHandler()
    captured = await handler.capture(None, ctx)
    (root / "notes" / "new.txt").mkdir()
    result = await handler.revert(None, ctx, captured.manifest)
    assert (result.reverted, result.skipped_reason) == (False, "path_unsafe")
    assert (root / "notes" / "new.txt").is_dir()
