"""Deterministic syscall-boundary regressions for CFIX (all bytes synthetic)."""
from __future__ import annotations

import base64
from dataclasses import replace
import json
import os
from pathlib import Path

import pytest

from sqwidix import cli, sync_transport as sync
from sqwidix.config import ModelConfig, SessionConfig
from test_sync_diff_three_way import env, put, digest, diff, apply, rollback


def test_standalone_sync_import_and_cli_help_without_integration():
    import subprocess
    import sys

    script = """
import builtins
import sys
sys.path[:0] = sys.argv[1:]
original = builtins.__import__
def standalone(name, *args, **kwargs):
    if name == 'dontdo' or name.startswith('dontdo.') or name == 'swarmdeck' or name.startswith('swarmdeck.'):
        raise ModuleNotFoundError(name)
    return original(name, *args, **kwargs)
builtins.__import__ = standalone
from sqwidix import sync_transport, cli
cli.main(['--help'])
"""
    result = subprocess.run([sys.executable, "-I", "-c", script,
                             str(Path(cli.__file__).resolve().parents[1]),
                             str(Path(sync.__file__).resolve().parents[1])],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout


@pytest.mark.parametrize("operation", ["diff", "apply"])
def test_missing_integrated_guard_fails_closed_before_mutation(env, monkeypatch, operation):
    import builtins

    cfg, root, staging = env
    put(root, "file.txt", b"base")
    put(staging, "file.txt", b"remote")
    original = builtins.__import__

    def missing(name, *args, **kwargs):
        if name == "dontdo.guards.files":
            raise ModuleNotFoundError(name)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing)
    with pytest.raises(sync.TransportError, match="install dontdo/ from the same"):
        if operation == "diff":
            diff(cfg, {"file.txt": digest(b"base")})
        else:
            apply(cfg, base_hashes={"file.txt": digest(b"base")})
    assert (root / "file.txt").read_bytes() == b"base"
    assert not (root / ".harness-staging/rollbacks").exists()


def receipt(root, result):
    return json.loads((root / ".harness-staging/rollbacks" /
                       result.rollback_id / "receipt.json").read_text())


@pytest.mark.parametrize("kind", ["model", "notify", "session", "named"])
def test_cfg_boundary_filters_union_before_any_image_read(env, monkeypatch, kind):
    cfg, root, staging = env
    rel = "scratch/notes.txt" if kind == "session" else "auth.dat"
    if kind == "model":
        cfg = replace(cfg, model=ModelConfig(key_file=str(root / rel)))
    elif kind == "notify":
        from sqwidix.config import NotifyConfig
        cfg = replace(cfg, notify=NotifyConfig(key_file=str(root / rel)))
    elif kind == "session":
        cfg = replace(cfg, session=SessionConfig(str(root / "scratch")))
    else:
        rel = "logs/private.txt"
    put(root, rel, b"SYNTHETIC excluded", 0o600)
    put(staging, rel, b"remote")
    original = sync._local_image

    def never_read_excluded(root_arg, path):
        assert path.as_posix() != rel
        return original(root_arg, path)

    monkeypatch.setattr(sync, "_local_image", never_read_excluded)
    assert diff(cfg, {rel: digest(b"SYNTHETIC excluded")}).entries == ()
    with pytest.raises(sync.TransportError, match="absent from diff"):
        apply(cfg, selected_files=[rel], base_hashes={rel: digest(b"SYNTHETIC excluded")})


def test_changed_cfg_rejects_old_report_and_rollback(env):
    cfg, root, staging = env
    put(root, "scratch/notes.txt", b"base")
    report = diff(cfg, {"scratch/notes.txt": digest(b"base")})
    blocked = replace(cfg, session=SessionConfig(str(root / "scratch")))
    with pytest.raises(sync.TransportError, match="excluded"):
        apply(blocked, report=report, selected_files=["scratch/notes.txt"])
    assert (root / "scratch/notes.txt").read_bytes() == b"base"
    put(staging, "scratch/notes.txt", b"remote")
    result = apply(cfg, base_hashes={"scratch/notes.txt": digest(b"base")})
    assert rollback(blocked, result).status == "partial"
    assert (root / "scratch/notes.txt").read_bytes() == b"remote"


def test_legitimate_missing_remote_addition_is_allowed(env):
    cfg, root, staging = env
    put(staging, "new/nested.txt", b"new")
    result = apply(cfg, base_hashes={})
    assert result.status == "complete"
    assert (root / "new/nested.txt").read_bytes() == b"new"


@pytest.mark.parametrize("phase", ["prepare", "after_syscall"])
def test_moved_parent_is_not_success_or_false_rollback(env, monkeypatch, phase):
    cfg, root, staging = env
    rel = "sub/file.txt"
    put(root, rel, b"base")
    put(staging, rel, b"remote")
    report = diff(cfg, {rel: digest(b"base")})
    outside = root.parent / "outside"
    fired = []
    original_fsync = sync.os.fsync
    original_rename = sync._atomic_rename

    def move():
        fired.append(True)
        (root / "sub").rename(outside)
        put(root, rel, b"base")
        put(outside, "file.txt", b"owner edit")

    def fsync(fd):
        target = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if phase == "prepare" and not fired and target.parent == root / "sub" and target.name.startswith(".harness-apply-"):
            move()
        return original_fsync(fd)

    def rename(*args):
        original_rename(*args)
        if phase == "after_syscall" and not fired:
            move()

    with monkeypatch.context() as hook:
        hook.setattr(sync.os, "fsync", fsync)
        hook.setattr(sync, "_atomic_rename", rename)
        result = apply(cfg, report=report)
    assert fired == [True]
    assert result.status == "partial" and result.errors and result.rollback_id
    assert (root / rel).read_bytes() == b"base"
    assert (outside / "file.txt").read_bytes() == b"owner edit"
    assert rollback(cfg, result).status == "partial"
    assert not receipt(root, result)["rolled_back"]


@pytest.mark.parametrize("operation", ["modify", "delete", "add"])
@pytest.mark.parametrize("edit", ["bytes", "mode", "inode"])
def test_writer_at_atomic_boundary_retains_actual_displaced_inode(env, monkeypatch, operation, edit):
    cfg, root, staging = env
    if operation != "add":
        put(root, "file.txt", b"base")
    if operation != "delete":
        put(staging, "file.txt", b"remote")
    report = diff(cfg, {"file.txt": digest(b"base")} if operation != "add" else {})
    original = sync._atomic_rename
    fired = []

    def writer(*args):
        if not fired:
            fired.append(True)
            if edit == "inode" and (root / "file.txt").exists():
                (root / "file.txt").unlink()
            put(root, "file.txt", b"owner edit" if edit != "mode" else b"base",
                0o700 if edit == "mode" else 0o644)
        return original(*args)

    with monkeypatch.context() as hook:
        hook.setattr(sync, "_atomic_rename", writer)
        result = apply(cfg, report=report, selected_files=["file.txt"])
    assert fired == [True]
    assert result.status == "partial" and result.errors and result.rollback_id
    op, = receipt(root, result)["operations"]
    if operation == "add":
        assert (root / "file.txt").read_bytes() == (b"base" if edit == "mode" else b"owner edit")
    else:
        displaced = root / op["quarantine"]
        assert displaced.read_bytes() == (b"base" if edit == "mode" else b"owner edit")
        assert base64.b64decode(op["displaced"]["data"]) == displaced.read_bytes()
        assert (displaced.stat().st_mode & 0o777) == (0o700 if edit == "mode" else 0o644)
    assert rollback(cfg, result).status == "partial"


def test_success_keeps_displaced_inode_for_already_open_writer(env):
    cfg, root, staging = env
    put(root, "file.txt", b"base")
    put(staging, "file.txt", b"remote")
    with (root / "file.txt").open("r+b") as writer:
        result = apply(cfg, base_hashes={"file.txt": digest(b"base")})
        assert result.status == "complete"
        op, = receipt(root, result)["operations"]
        writer.seek(0)
        writer.write(b"late owner work")
        writer.flush()
    assert (root / op["quarantine"]).read_bytes() == b"late owner work"
    assert (root / "file.txt").read_bytes() == b"remote"
    assert rollback(cfg, result).status == "partial"
    assert (root / op["quarantine"]).read_bytes() == b"late owner work"


def test_same_bytes_replaced_inode_is_still_partial(env, monkeypatch):
    cfg, root, staging = env
    put(root, "file.txt", b"base")
    put(staging, "file.txt", b"remote")
    original = sync._atomic_rename

    def replace_inode(*args):
        put(root, "owner-temp.txt", b"base")
        os.replace(root / "owner-temp.txt", root / "file.txt")
        return original(*args)

    monkeypatch.setattr(sync, "_atomic_rename", replace_inode)
    result = apply(cfg, base_hashes={"file.txt": digest(b"base")})
    assert result.status == "partial"
    op, = receipt(root, result)["operations"]
    assert op["displaced_inode"] != op["expected_displaced_inode"]
    assert (root / op["quarantine"]).read_bytes() == b"base"


def test_rollback_writer_race_keeps_work_and_cannot_claim_restored(env, monkeypatch):
    cfg, root, staging = env
    put(root, "file.txt", b"base")
    put(staging, "file.txt", b"remote")
    result = apply(cfg, base_hashes={"file.txt": digest(b"base")})
    original = sync._atomic_rename

    def writer(*args):
        put(root, "file.txt", b"owner rollback edit")
        return original(*args)

    with monkeypatch.context() as hook:
        hook.setattr(sync, "_atomic_rename", writer)
        restored = rollback(cfg, result)
    assert restored.status == "partial"
    op, = receipt(root, result)["operations"]
    assert (root / op["recovery"]["quarantine"]).read_bytes() == b"owner rollback edit"
    assert not receipt(root, result)["rolled_back"]
    assert rollback(cfg, result).status == "partial"


def test_receipt_fsync_after_mutation_cannot_hide_late_parent_move(env, monkeypatch):
    cfg, root, staging = env
    put(root, "sub/file.txt", b"base")
    put(staging, "sub/file.txt", b"remote")
    original = sync._write_local_receipt
    outside = root.parent / "outside"
    fired = []

    def receipt_write(path, data):
        original(path, data)
        if not fired and data["operations"][0].get("state") == "complete":
            fired.append(True)
            (root / "sub").rename(outside)
            put(root, "sub/file.txt", b"base")

    with monkeypatch.context() as hook:
        hook.setattr(sync, "_write_local_receipt", receipt_write)
        result = apply(cfg, base_hashes={"sub/file.txt": digest(b"base")})
    assert fired == [True] and result.status == "partial"
    assert (outside / "file.txt").read_bytes() == b"remote"
    assert rollback(cfg, result).status == "partial"


def test_unsupported_atomic_primitive_fails_before_workspace_write(env, monkeypatch):
    cfg, root, staging = env
    put(staging, "new/file.txt", b"remote")

    def unsupported():
        raise sync.TransportError("unsupported primitive")

    monkeypatch.setattr(sync, "_require_atomic_rename", unsupported)
    with pytest.raises(sync.TransportError, match="unsupported"):
        apply(cfg, base_hashes={})
    assert not (root / "new").exists()
    assert not (root / ".harness-staging/rollbacks").exists()


def test_cli_real_partial_apply_is_nonzero_with_errors_and_recovery_handle(env, monkeypatch, capsys):
    cfg, root, staging = env
    for name in ("a.txt", "b.txt"):
        put(staging, name, b"remote")
    original = sync._replace_local_image
    orig_apply = sync.apply_local_diff
    observed = []

    def fail_second(root_arg, rel, before, after):
        if rel.name == "b.txt":
            raise OSError("synthetic second-file failure")
        return original(root_arg, rel, before, after)

    def observe(*args, **kwargs):
        result = orig_apply(*args, **kwargs)
        observed.append(result)
        return result

    monkeypatch.setattr(cli, "load", lambda _: cfg)
    monkeypatch.setattr(sync, "apply_local_diff", observe)
    monkeypatch.setattr(sync, "_replace_local_image", fail_second)
    code = cli.main(["sync", "apply", "--staging-id", "stage-1", "--files", "a.txt", "b.txt"])
    result, = observed
    output = capsys.readouterr()
    assert code != 0 and result.status == "partial"
    assert result.applied == ("a.txt",)
    assert (root / "a.txt").read_bytes() == b"remote"
    assert not (root / "b.txt").exists()
    assert "partial" in output.err and result.rollback_id in output.err
    assert all(error in output.err for error in result.errors)
    monkeypatch.setattr(sync, "_replace_local_image", original)
    assert rollback(cfg, result).status == "rolled_back"


@pytest.mark.parametrize("phase", ["attempted", "prepared"])
@pytest.mark.parametrize("operation", ["modify", "add", "delete"])
def test_crash_before_mutation_never_undoes_owner_postimage(env, monkeypatch, phase, operation):
    cfg, root, staging = env
    if operation != "add":
        put(root, "file.txt", b"base")
    if operation != "delete":
        put(staging, "file.txt", b"remote")
    original = sync._write_local_receipt
    captured = []

    class ProcessDeath(BaseException):
        pass

    def crash(path, data):
        original(path, data)
        op, = data["operations"]
        if ((phase == "attempted" and data["attempted"] and "state" not in op)
                or (phase == "prepared" and op.get("state") == "prepared")):
            captured.append(path)
            raise ProcessDeath()

    with monkeypatch.context() as hook:
        hook.setattr(sync, "_write_local_receipt", crash)
        with pytest.raises(ProcessDeath):
            apply(cfg, base_hashes={} if operation == "add" else {"file.txt": digest(b"base")},
                  selected_files=["file.txt"])
    path, = captured
    assert (root / "file.txt").read_bytes() == b"base" if operation != "add" else not (root / "file.txt").exists()
    if operation == "delete":
        (root / "file.txt").unlink()
    else:
        put(root, "file.txt", b"remote")
    owner_inode = (root / "file.txt").stat().st_ino if operation != "delete" else None
    result = sync.ApplyResult("stage-1", (), (), (), rollback_id=path.parent.name)
    restored = rollback(cfg, result)
    assert restored.status == "partial" and restored.applied == ()
    assert restored.conflicts == ("file.txt",)
    if operation == "delete":
        assert not (root / "file.txt").exists()
    else:
        assert (root / "file.txt").read_bytes() == b"remote"
        assert (root / "file.txt").stat().st_ino == owner_inode
    assert not receipt(root, result)["rolled_back"]
    assert "recovery" not in receipt(root, result)["operations"][0]


@pytest.mark.parametrize("operation", ["modify", "add", "conflict"])
def test_rollback_preserves_same_bytes_new_inode(env, operation):
    cfg, root, staging = env
    if operation != "add":
        put(root, "file.txt", b"base")
    put(staging, "file.txt", b"remote")
    result = apply(cfg, base_hashes={"file.txt": digest(b"base")} if operation == "modify" else {})
    assert result.status == "complete"
    op, = receipt(root, result)["operations"]
    target = root / op["path"]
    assert op["installed_inode"] == [target.stat().st_dev, target.stat().st_ino]
    put(root, "owner-temp.txt", b"remote")
    os.replace(root / "owner-temp.txt", target)
    owner_inode = target.stat().st_ino
    assert owner_inode != op["installed_inode"][1]
    restored = rollback(cfg, result)
    assert restored.status == "partial" and restored.applied == ()
    assert target.read_bytes() == b"remote" and target.stat().st_ino == owner_inode
    assert not receipt(root, result)["rolled_back"]


@pytest.mark.parametrize("missing", ["installed_inode", "displaced_inode", "state"])
def test_legacy_receipt_without_ownership_evidence_is_not_migrated(env, missing):
    cfg, root, staging = env
    put(root, "file.txt", b"base")
    put(staging, "file.txt", b"remote")
    result = apply(cfg, base_hashes={"file.txt": digest(b"base")})
    data = receipt(root, result)
    del data["operations"][0][missing]
    path = root / ".harness-staging/rollbacks" / result.rollback_id / "receipt.json"
    path.write_text(json.dumps(data))
    original = path.read_bytes()
    assert rollback(cfg, result).status == "partial"
    assert (root / "file.txt").read_bytes() == b"remote"
    assert path.read_bytes() == original


@pytest.mark.parametrize("malformation", ["missing_quarantine", "recovery_list", "source_none",
                                          "recovery_quarantine", "inode_string", "lineage_dict"])
def test_all_receipt_evidence_prevalidated_before_any_restore(env, malformation):
    cfg, root, staging = env
    for name in ("a.txt", "b.txt"):
        put(root, name, b"base")
        put(staging, name, b"remote")
    result = apply(cfg, base_hashes={name: digest(b"base") for name in ("a.txt", "b.txt")})
    data = receipt(root, result)
    op = data["operations"][0]
    if malformation == "missing_quarantine":
        del op["quarantine"]
    elif malformation == "recovery_list":
        op["recovery"] = []
    elif malformation == "source_none":
        op["source"] = None
    elif malformation == "recovery_quarantine":
        op["recovery"] = dict(op, quarantine=None)
    elif malformation == "inode_string":
        op["installed_inode"] = "not-an-identity"
    else:
        op["lineage"] = {}
    path = root / ".harness-staging/rollbacks" / result.rollback_id / "receipt.json"
    path.write_text(json.dumps(data))
    original = path.read_bytes()
    with pytest.raises(sync.TransportError, match="corrupted"):
        rollback(cfg, result)
    assert all((root / name).read_bytes() == b"remote" for name in ("a.txt", "b.txt"))
    assert path.read_bytes() == original


def test_parent_moved_immediately_before_syscall_preserves_displaced_versions(env, monkeypatch):
    cfg, root, staging = env
    put(root, "sub/file.txt", b"base")
    put(staging, "sub/file.txt", b"remote")
    outside = root.parent / "outside"
    original = sync._atomic_rename
    fired = []

    def move(*args):
        if not fired:
            fired.append(True)
            (root / "sub").rename(outside)
            put(root, "sub/file.txt", b"replacement parent")
            put(outside, "file.txt", b"owner edit")
        return original(*args)

    with monkeypatch.context() as hook:
        hook.setattr(sync, "_atomic_rename", move)
        result = apply(cfg, base_hashes={"sub/file.txt": digest(b"base")})
    assert fired == [True] and result.status == "partial" and result.errors
    op, = receipt(root, result)["operations"]
    quarantine = outside / Path(op["quarantine"]).name
    assert (root / "sub/file.txt").read_bytes() == b"replacement parent"
    # The descriptor still points into the moved parent: no absolute containment.
    assert (outside / "file.txt").read_bytes() == b"remote"
    assert quarantine.read_bytes() == b"owner edit"
    assert base64.b64decode(op["before"]["data"]) == b"base"
    assert base64.b64decode(op["after"]["data"]) == b"remote"
    assert rollback(cfg, result).status == "partial"
    assert quarantine.read_bytes() == b"owner edit"
    assert not receipt(root, result)["rolled_back"]
