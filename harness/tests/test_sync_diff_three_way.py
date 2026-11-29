"""Local three-way result application and reversible selected-set receipts."""

from __future__ import annotations

import hashlib
import json
import stat
from pathlib import Path

import pytest

from harness.config import Config, SessionConfig, WorkspaceConfig
from harness.profile import ServerProfile
from harness import sync_transport as sync


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    staging = root / ".harness-staging" / "downloads" / "stage-1"
    staging.mkdir(parents=True)
    profile = ServerProfile(
        owner_id="owner-1", server_id="srv-1", host="example.invalid", user="worker",
        workspace="/srv/project", fingerprint="SHA256:" + "A" * 43, key_ref="test-ref",
    )
    cfg = Config(server=profile, workspace=WorkspaceConfig(str(root)),
                 session=SessionConfig(str(tmp_path / "sessions")))
    return cfg, root, staging


def put(root, rel, data, mode=0o644):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(mode)


def diff(cfg, base):
    return sync.compute_local_diff(cfg, owner_id="owner-1", staging_id="stage-1", base_hashes=base)


def apply(cfg, **kwargs):
    return sync.apply_local_diff(cfg, owner_id="owner-1", staging_id="stage-1", **kwargs)


def rollback(cfg, result):
    return sync.rollback_local_diff(cfg, owner_id="owner-1", staging_id="stage-1",
                                    rollback_id=result.rollback_id)


@pytest.mark.parametrize("base,local,remote,status", [
    (b"base", b"local", b"base", "local_only"),
    (b"base", None, b"base", "local_only"),
    (b"base", b"base", None, "deleted"),
    (b"base", None, b"remote", "conflict"),
    (b"base", b"local", None, "conflict"),
    (b"base", None, None, "unchanged"),
    (b"base", b"base", b"remote", "modified"),
    (b"base", b"local", b"remote", "conflict"),
    (b"base", b"same", b"same", "unchanged"),
    (b"base", b"base", b"base", "unchanged"),
    (None, b"local", b"remote", "conflict"),
    (None, b"same", b"same", "unchanged"),
    (None, None, b"remote", "added"),
    (None, b"local", None, "local_only"),
])
def test_three_way_matrix(env, base, local, remote, status):
    cfg, root, staging = env
    if local is not None:
        put(root, "file.txt", local)
    if remote is not None:
        put(staging, "file.txt", remote)
    report = diff(cfg, {"file.txt": digest(base)} if base is not None else {})
    assert len(report.entries) == 1
    entry = report.entries[0]
    assert entry.status == status
    assert entry.local_sha256 == (digest(local) if local is not None else None)
    assert entry.remote_sha256 == (digest(remote) if remote is not None else None)
    if status == "deleted":
        assert report.deleted == ("file.txt",)
        assert "/dev/null" in entry.unified_diff
        assert report.to_dict()["deleted"] == ["file.txt"]
    result = apply(cfg, report=report, selected_files=["file.txt"])
    assert result.status == "complete"
    expected = remote if status in {"added", "modified", "deleted"} else local
    assert (root / "file.txt").read_bytes() == expected if expected is not None else not (root / "file.txt").exists()
    if status == "conflict":
        assert result.conflicts == ("file.txt",)
        copy = root / "file.txt.conflict-stage-1"
        assert copy.read_bytes() == remote if remote is not None else not copy.exists()


def test_selected_subset_deletion_and_exact_rollback(env):
    cfg, root, staging = env
    base = {"remove.bin": digest(b"\0old\xff"), "change.txt": digest(b"old")}
    put(root, "remove.bin", b"\0old\xff", 0o751)
    put(root, "change.txt", b"old", 0o640)
    put(staging, "change.txt", b"new", 0o755)
    put(staging, "nested/new.bin", b"\0new\xff", 0o600)
    report = diff(cfg, base)
    result = apply(cfg, report=report, selected_files=["remove.bin", "nested/new.bin"])
    assert set(result.applied) == {"remove.bin", "nested/new.bin"}
    assert (root / "change.txt").read_bytes() == b"old"
    assert not (root / "remove.bin").exists()
    receipt = root / ".harness-staging/rollbacks" / result.rollback_id / "receipt.json"
    assert stat.S_IMODE(receipt.stat().st_mode) == 0o600
    assert {op["path"] for op in json.loads(receipt.read_text())["operations"]} == set(result.applied)
    restored = rollback(cfg, result)
    assert restored.status == "rolled_back"
    assert (root / "remove.bin").read_bytes() == b"\0old\xff"
    assert stat.S_IMODE((root / "remove.bin").stat().st_mode) == 0o751
    assert not (root / "nested/new.bin").exists()
    assert rollback(cfg, result).applied == ()
    again = apply(cfg, base_hashes=base, selected_files=["remove.bin", "nested/new.bin"])
    assert again.rollback_id != result.rollback_id
    assert rollback(cfg, again).status == "rolled_back"


def test_deletion_requires_explicit_selection(env):
    cfg, root, _ = env
    put(root, "gone.txt", b"base")
    result = apply(cfg, base_hashes={"gone.txt": digest(b"base")})
    assert result.applied == ()
    assert result.skipped == ("gone.txt",)
    assert (root / "gone.txt").read_bytes() == b"base"


def test_binary_apply_restores_content_and_modes_and_does_not_touch_tmp(env):
    cfg, root, staging = env
    put(root, "file.bin", b"\0old", 0o751)
    put(root, "file.bin.tmp", b"user temp")
    put(staging, "file.bin", b"\0new", 0o640)
    report = diff(cfg, {"file.bin": digest(b"\0old")})
    assert report.entries[0].unified_diff == "Binary file file.bin differs\n"
    result = apply(cfg, report=report)
    assert (root / "file.bin").read_bytes() == b"\0new"
    assert stat.S_IMODE((root / "file.bin").stat().st_mode) == 0o640
    assert rollback(cfg, result).status == "rolled_back"
    assert (root / "file.bin").read_bytes() == b"\0old"
    assert stat.S_IMODE((root / "file.bin").stat().st_mode) == 0o751
    assert (root / "file.bin.tmp").read_bytes() == b"user temp"


@pytest.mark.parametrize("side,change", [
    ("local", "edit"), ("remote", "edit"), ("local", "delete"),
    ("remote", "delete"), ("local", "mode"), ("remote", "mode"),
])
def test_reviewed_diff_rejects_changed_images_before_any_write(env, side, change):
    cfg, root, staging = env
    for name in ("a.txt", "z.txt"):
        put(root, name, b"base")
        put(staging, name, b"remote")
    report = diff(cfg, {name: digest(b"base") for name in ("a.txt", "z.txt")})
    changed = (root if side == "local" else staging) / "z.txt"
    if change == "edit":
        changed.write_bytes(b"new edit")
    elif change == "delete":
        changed.unlink()
    else:
        changed.chmod(0o700)
    with pytest.raises(sync.TransportError, match="changed since diff"):
        apply(cfg, report=report)
    assert (root / "a.txt").read_bytes() == b"base"


def test_selection_does_not_revalidate_unselected_content(env):
    cfg, root, staging = env
    put(staging, "a.txt", b"a")
    put(staging, "b.txt", b"b")
    report = diff(cfg, {})
    put(staging, "b.txt", b"changed")
    result = apply(cfg, report=report, selected_files=["a.txt"])
    assert result.applied == ("a.txt",)
    assert not (root / "b.txt").exists()


def test_repeated_apply_and_rollback_conflict_copies(env):
    cfg, root, staging = env
    put(root, "file.txt", b"local", 0o600)
    put(staging, "file.txt", b"remote", 0o640)
    first = apply(cfg, base_hashes={})
    assert first.conflict_copies == ("file.txt.conflict-stage-1",)
    second = apply(cfg, base_hashes={})
    assert second.conflict_copies == ()
    assert second.rollback_id is None
    assert (root / "file.txt").read_bytes() == b"local"
    assert rollback(cfg, first).status == "rolled_back"
    assert not (root / "file.txt.conflict-stage-1").exists()
    assert (root / "file.txt").read_bytes() == b"local"


def test_repeated_apply_is_noop_and_does_not_replace_first_receipt(env):
    cfg, root, staging = env
    put(root, "file.txt", b"base")
    put(staging, "file.txt", b"remote")
    base = {"file.txt": digest(b"base")}
    first = apply(cfg, base_hashes=base)
    second = apply(cfg, base_hashes=base)
    assert second.applied == ()
    assert second.rollback_id is None
    assert rollback(cfg, first).status == "rolled_back"
    assert (root / "file.txt").read_bytes() == b"base"


@pytest.mark.parametrize("change", ["edit", "mode", "delete"])
def test_rollback_preserves_new_local_work_and_reports_partial(env, change):
    cfg, root, staging = env
    for name in ("a.txt", "b.txt"):
        put(root, name, b"base")
        put(staging, name, b"remote")
    result = apply(cfg, base_hashes={name: digest(b"base") for name in ("a.txt", "b.txt")})
    file = root / "b.txt"
    # Keep the original inode alive so deletion/recreation cannot recycle it.
    with file.open("rb") as installed:
        installed_inode = file.stat().st_ino
        if change == "edit":
            file.write_bytes(b"owner edit")
        elif change == "mode":
            file.chmod(0o700)
        else:
            file.unlink()
        restored = rollback(cfg, result)
        assert restored.status == "partial"
        assert restored.conflicts == ("b.txt",)
        assert (root / "a.txt").read_bytes() == b"base"
        assert file.read_bytes() == b"owner edit" if change == "edit" else (
            stat.S_IMODE(file.stat().st_mode) == 0o700 if change == "mode" else not file.exists()
        )
        put(root, "b.txt", b"remote")
        owner_inode = file.stat().st_ino
        retry = rollback(cfg, result)
        if change == "delete":
            assert installed.fileno() >= 0 and owner_inode != installed_inode
            assert retry.status == "partial" and retry.conflicts == ("b.txt",)
            assert file.read_bytes() == b"remote" and file.stat().st_ino == owner_inode
        else:
            assert retry.status == "rolled_back"
            assert file.read_bytes() == b"base"


def test_completed_rollback_does_not_undo_subsequent_reapply(env):
    cfg, root, staging = env
    put(root, "file.txt", b"base")
    put(staging, "file.txt", b"remote")
    base = {"file.txt": digest(b"base")}
    first = apply(cfg, base_hashes=base)
    assert rollback(cfg, first).status == "rolled_back"
    second = apply(cfg, base_hashes=base)
    assert rollback(cfg, first).status == "partial"
    assert (root / "file.txt").read_bytes() == b"remote"
    assert rollback(cfg, second).status == "rolled_back"


def test_apply_revalidates_again_after_receipt_before_each_write(env, monkeypatch):
    cfg, root, staging = env
    for name in ("a.txt", "b.txt"):
        put(root, name, b"base")
        put(staging, name, b"remote")
    original = sync._replace_local_image

    def interleave(root_arg, rel, before, after):
        original(root_arg, rel, before, after)
        if rel.as_posix() == "a.txt":
            put(staging, "b.txt", b"changed after first write")

    monkeypatch.setattr(sync, "_replace_local_image", interleave)
    result = apply(cfg, base_hashes={name: digest(b"base") for name in ("a.txt", "b.txt")})
    assert result.status == "partial"
    assert result.applied == ("a.txt",)
    assert result.rollback_id
    assert (root / "b.txt").read_bytes() == b"base"
    monkeypatch.setattr(sync, "_replace_local_image", original)
    assert rollback(cfg, result).status == "rolled_back"
    assert (root / "a.txt").read_bytes() == b"base"


def test_unknown_selected_path_is_reported(env):
    cfg, _, _ = env
    with pytest.raises(sync.TransportError, match="absent from diff"):
        apply(cfg, base_hashes={}, selected_files=["missing.txt"])


def test_no_baseline_does_not_infer_remote_deletion(env):
    cfg, root, _ = env
    put(root, "file.txt", b"local")
    report = diff(cfg, None)
    assert report.entries[0].status == "local_only"
    assert apply(cfg, report=report, selected_files=["file.txt"]).applied == ()


@pytest.mark.parametrize("side", ["local", "remote"])
def test_absent_image_appearing_after_diff_is_detected(env, side):
    cfg, root, staging = env
    if side == "local":
        put(staging, "file.txt", b"remote addition")
        base = {}
    else:
        put(root, "file.txt", b"base")
        base = {"file.txt": digest(b"base")}
    report = diff(cfg, base)
    put(root if side == "local" else staging, "file.txt", b"new work")
    with pytest.raises(sync.TransportError, match="changed since diff"):
        apply(cfg, report=report, selected_files=["file.txt"])


def test_empty_selection_does_not_create_receipt(env):
    cfg, root, staging = env
    put(staging, "new.txt", b"new")
    result = apply(cfg, base_hashes={}, selected_files=[])
    assert result.rollback_id is None
    assert not (root / "new.txt").exists()
    assert not (root / ".harness-staging/rollbacks").exists()


def test_partial_rollback_retry_preserves_recreated_postimage(env):
    cfg, root, staging = env
    for name in ("a.txt", "b.txt"):
        put(root, name, b"base")
        put(staging, name, b"remote")
    result = apply(cfg, base_hashes={name: digest(b"base") for name in ("a.txt", "b.txt")})
    put(root, "b.txt", b"owner edit")
    assert rollback(cfg, result).applied == ("a.txt",)
    # Owner independently recreates the postimage after this path was restored.
    put(root, "a.txt", b"remote")
    retry = rollback(cfg, result)
    assert retry.status == "partial"
    assert set(retry.conflicts) == {"a.txt", "b.txt"}
    assert (root / "a.txt").read_bytes() == b"remote"


def test_unattempted_operation_not_undone_if_postimage_appears(env, monkeypatch):
    cfg, root, staging = env
    for name in ("a.txt", "b.txt"):
        put(root, name, b"base")
        put(staging, name, b"remote")
    original = sync._replace_local_image

    def interleave(root_arg, rel, before, after):
        original(root_arg, rel, before, after)
        if rel.as_posix() == "a.txt":
            put(staging, "b.txt", b"changed")

    monkeypatch.setattr(sync, "_replace_local_image", interleave)
    result = apply(cfg, base_hashes={name: digest(b"base") for name in ("a.txt", "b.txt")})
    assert result.status == "partial"
    monkeypatch.setattr(sync, "_replace_local_image", original)
    put(root, "b.txt", b"remote")
    restored = rollback(cfg, result)
    assert restored.status == "partial"
    assert restored.conflicts == ("b.txt",)
    assert (root / "b.txt").read_bytes() == b"remote"


def test_receipt_contains_selected_preimages_and_corruption_is_detected(env):
    cfg, root, staging = env
    put(root, "file.txt", b"base", 0o751)
    put(staging, "file.txt", b"remote")
    put(root, "local.txt", b"owner work", 0o600)
    result = apply(cfg, base_hashes={"file.txt": digest(b"base")})
    path = root / ".harness-staging/rollbacks" / result.rollback_id / "receipt.json"
    receipt = json.loads(path.read_text())
    selected = {image["path"]: image for image in receipt["selected"]}
    assert selected["local.txt"]["local"]["sha256"] == digest(b"owner work")
    assert selected["local.txt"]["local"]["mode"] == 0o600
    assert selected["local.txt"]["remote"]["data"] is None
    receipt["operations"][0]["before"]["sha256"] = "corrupted"
    path.write_text(json.dumps(receipt))
    with pytest.raises(sync.TransportError, match="corrupted rollback image"):
        rollback(cfg, result)
    assert (root / "file.txt").read_bytes() == b"remote"


def test_absence_is_distinct_from_empty_file(env):
    cfg, root, staging = env
    put(root, "empty.txt", b"", 0o600)
    report = diff(cfg, {"empty.txt": digest(b"")})
    assert report.deleted == ("empty.txt",)
    result = apply(cfg, report=report, selected_files=["empty.txt"])
    assert not (root / "empty.txt").exists()
    assert rollback(cfg, result).status == "rolled_back"
    assert (root / "empty.txt").read_bytes() == b""
    assert stat.S_IMODE((root / "empty.txt").stat().st_mode) == 0o600
    put(staging, "added-empty.txt", b"")
    addition = apply(cfg, base_hashes={}, selected_files=["added-empty.txt"])
    assert (root / "added-empty.txt").exists()
    assert rollback(cfg, addition).status == "rolled_back"
    assert not (root / "added-empty.txt").exists()
