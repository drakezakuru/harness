"""Negative path, capacity, filesystem and namespace-readiness scratch cases."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from dontdo.guards import swarm_scratch as guard
from dontdo.guards.base import GuardViolation
from dontdo.guards.space import FsStat
from swarmdeck.services import swarm_scratch as service


@pytest.fixture
def disk(monkeypatch):
    monkeypatch.setattr(
        guard, "disk_mount", lambda path, **kwargs: guard.Mount(Path("/"), "ext4", (0, 1), 1)
    )


@pytest.mark.parametrize("operation", ["../escape", "a/b", "", "..", "a\x00b", "x" * 81])
def test_invalid_operation_has_no_allocation(tmp_path, operation, disk):
    with pytest.raises(GuardViolation):
        service.allocate(tmp_path, operation=operation)
    assert not (tmp_path / "scratch").exists()


@pytest.mark.parametrize("uid,gid", [(-1, 1), (1, -1), (True, 1), ("1", 1)])
def test_invalid_identity(tmp_path, disk, uid, gid):
    with pytest.raises(GuardViolation):
        service.allocate(tmp_path, uid=uid, gid=gid)


def test_nonroot_cannot_select_other_identity(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 123)
    monkeypatch.setattr(os, "getegid", lambda: 123)
    with pytest.raises(GuardViolation):
        guard.identity(124, 123)


@pytest.mark.parametrize("root_kind", ["root-link", "parent-link", "workspace-link"])
def test_symlinks_in_allocation_path(tmp_path, disk, root_kind):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    if root_kind == "root-link":
        root = link
    elif root_kind == "parent-link":
        root = link / "scratch"
    else:
        workspace, root = link, None
    with pytest.raises(GuardViolation):
        service.allocate(workspace, root=root)
    assert not list(target.iterdir())


def test_changed_leaf_symlink_is_rejected(tmp_path, disk):
    scratch = service.allocate(tmp_path)
    scratch.tmp.rmdir()
    scratch.tmp.symlink_to(scratch.cache)
    with pytest.raises(GuardViolation):
        scratch.namespace_argv(["true"], tmp_path)


def test_changed_leaf_permissions_are_rejected(tmp_path, disk):
    scratch = service.allocate(tmp_path)
    scratch.cache.chmod(0o777)
    with pytest.raises(GuardViolation):
        scratch.bind_properties()


@pytest.mark.parametrize("root", [Path("relative"), Path("/")])
def test_root_must_be_explicit_absolute_directory(tmp_path, disk, root):
    with pytest.raises(GuardViolation):
        service.allocate(tmp_path, root=root)


def test_workspace_or_ancestor_is_not_allocation_root(tmp_path, disk):
    with pytest.raises(GuardViolation):
        service.allocate(tmp_path, root=tmp_path)
    with pytest.raises(GuardViolation):
        service.allocate(tmp_path, root=tmp_path.parent)


def test_writable_shared_root_is_rejected(tmp_path, disk):
    root = tmp_path / "scratch"
    root.mkdir(mode=0o777)
    root.chmod(0o777)
    with pytest.raises(GuardViolation):
        service.allocate(tmp_path)


@pytest.mark.parametrize("filesystem", ["tmpfs", "ramfs", "overlay", "proc", "unknown"])
def test_memory_or_unproven_filesystem_rejected(tmp_path, monkeypatch, filesystem):
    device = tmp_path.stat().st_dev
    mount = guard.Mount(tmp_path, filesystem, (os.major(device), os.minor(device)), 1)
    monkeypatch.setattr(guard, "read_mountinfo", lambda: [mount])
    with pytest.raises(GuardViolation):
        guard.disk_mount(tmp_path)


def test_device_must_match_actual_mount_not_filesystem_label(tmp_path, monkeypatch):
    monkeypatch.setattr(
        guard, "read_mountinfo", lambda: [guard.Mount(tmp_path, "ext4", (99999, 99999), 1)]
    )
    with pytest.raises(GuardViolation):
        guard.disk_mount(tmp_path)


def test_longest_covering_mount_wins(tmp_path, monkeypatch):
    device = tmp_path.stat().st_dev
    major_minor = (os.major(device), os.minor(device))
    monkeypatch.setattr(
        guard,
        "read_mountinfo",
        lambda: [
            guard.Mount(Path("/"), "ext4", major_minor, 1),
            guard.Mount(tmp_path, "tmpfs", major_minor, 2),
        ],
    )
    with pytest.raises(GuardViolation):
        guard.disk_mount(tmp_path)


def test_scratch_must_stay_on_workspace_device(tmp_path, monkeypatch):
    device = tmp_path.stat().st_dev
    monkeypatch.setattr(
        guard,
        "read_mountinfo",
        lambda: [guard.Mount(Path("/"), "ext4", (os.major(device), os.minor(device)), 1)],
    )
    with pytest.raises(GuardViolation):
        guard.disk_mount(tmp_path, expected_device=device + 1)


@pytest.mark.parametrize(
    "free", [FsStat(0, 100), FsStat(1000000000, 0), FsStat(1000000000, 100, False)]
)
def test_bytes_and_inodes_fail_closed(tmp_path, monkeypatch, free):
    device = tmp_path.stat().st_dev
    monkeypatch.setattr(
        guard,
        "read_mountinfo",
        lambda: [guard.Mount(Path("/"), "ext4", (os.major(device), os.minor(device)), 1)],
    )
    monkeypatch.setattr(guard, "statvfs", lambda _: free)
    with pytest.raises(GuardViolation):
        guard.disk_mount(tmp_path)


def test_inaccessible_statvfs_fails_closed(tmp_path, monkeypatch):
    device = tmp_path.stat().st_dev
    monkeypatch.setattr(
        guard,
        "read_mountinfo",
        lambda: [guard.Mount(Path("/"), "ext4", (os.major(device), os.minor(device)), 1)],
    )

    def inaccessible(_):
        raise PermissionError("denied")

    monkeypatch.setattr(guard, "statvfs", inaccessible)
    with pytest.raises(GuardViolation):
        guard.disk_mount(tmp_path)


def test_unavailable_mountinfo_fails_closed(monkeypatch):
    monkeypatch.setattr(
        Path, "read_text", lambda *args, **kwargs: (_ for _ in ()).throw(PermissionError("denied"))
    )
    with pytest.raises(GuardViolation):
        guard.read_mountinfo()


def test_unavailable_bwrap_is_explicit(monkeypatch, tmp_path, capsys):
    import shutil

    monkeypatch.setattr(shutil, "which", lambda _: None)
    assert service.main(["run", "--workspace", str(tmp_path), "--", "true"]) == 125
    assert "bubblewrap" in capsys.readouterr().err
    assert not (tmp_path / "scratch").exists()


@pytest.mark.parametrize("command", [[], [""], ["bad\x00command"]])
def test_invalid_namespace_command(tmp_path, command):
    with pytest.raises(GuardViolation):
        guard.namespace_request(command, tmp_path, None)


def test_existing_or_symlink_pid_receipt_is_rejected(tmp_path):
    receipt = tmp_path / "pid"
    receipt.write_text("123\n")
    with pytest.raises(GuardViolation):
        guard.namespace_request(["true"], tmp_path, receipt)
    receipt.unlink()
    receipt.symlink_to(tmp_path / "missing")
    with pytest.raises(GuardViolation):
        guard.namespace_request(["true"], tmp_path, receipt)


def test_namespace_verification_failure_never_emits_pid(tmp_path):
    receipt = tmp_path / "pid"
    payload = {
        "command": [sys.executable, "-c", "pass"],
        "pid_file": str(receipt),
        "mounts": {"/tmp": [-1, -1]},
    }
    result = subprocess.run(
        [sys.executable, "-I", "-c", service._NAMESPACE_EXEC, json.dumps(payload)],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "bind verification failed" in result.stderr
    assert not receipt.exists()


def test_exec_failure_removes_only_own_pid_receipt(tmp_path):
    executable = tmp_path / "broken"
    executable.write_text("#!/nonexistent-interpreter\n")
    executable.chmod(0o700)
    receipt = tmp_path / "pid"
    payload = {"command": [str(executable)], "pid_file": str(receipt), "mounts": {}}
    result = subprocess.run(
        [sys.executable, "-I", "-c", service._NAMESPACE_EXEC, json.dumps(payload)],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert not receipt.exists()


@pytest.mark.parametrize("tracked", [False, True])
def test_owner_scratch_collision_is_not_hidden(tmp_path, disk, tracked):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    owner = scratch / "owner.txt"
    owner.write_text("owner work")
    if tracked:
        subprocess.run(["git", "-C", str(tmp_path), "add", "scratch/owner.txt"], check=True)
    exclude = tmp_path / ".git/info/exclude"
    before = exclude.read_bytes()
    with pytest.raises(GuardViolation):
        service.allocate(tmp_path)
    assert owner.read_text() == "owner work"
    assert exclude.read_bytes() == before
    assert not (scratch / ".swarm-scratch-root.json").exists()


def test_copy_base_does_not_omit_tracked_managed_scratch(tmp_path, disk):
    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    service.allocate(source)
    owner = source / "scratch/owner"
    owner.write_text("owner work")
    subprocess.run(["git", "-C", str(source), "add", "-f", "scratch/owner"], check=True)
    destination = tmp_path / "clone"
    with pytest.raises(GuardViolation):
        service.copy_base(source, destination)
    assert not destination.exists()
    assert owner.read_text() == "owner work"


def test_invalid_provenance_marker_is_rejected(tmp_path, disk):
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    (scratch / ".swarm-scratch-root.json").write_text("{}")
    with pytest.raises(GuardViolation):
        service.allocate(tmp_path)


def test_git_exclude_symlink_is_rejected(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    exclude = tmp_path / ".git/info/exclude"
    exclude.unlink()
    target = tmp_path / "owner-data"
    target.write_text("original")
    exclude.symlink_to(target)
    with pytest.raises(GuardViolation):
        service.exclude_from_git(tmp_path)
    assert target.read_text() == "original"
