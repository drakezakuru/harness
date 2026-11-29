"""B10/B28: scratch paths, mount evidence and allocation preconditions."""

from __future__ import annotations

import json
import os
import re
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from dontdo.guards.base import GuardViolation
from dontdo.guards.paths import open_parent_at, safe_relative_name
from dontdo.guards.space import require_free_space, statvfs

# These filesystem types provide persistent storage; overlay needs separate backing-store proof.
DISK_FILESYSTEMS = frozenset({"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "bcachefs"})
MIN_FREE_BYTES = 64 * 1024 * 1024
MIN_FREE_INODES = 32
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

# Used by the dependency-free namespace helper before it emits a target PID receipt.
NAMESPACE_CHECK = r"""
import json, os, shutil, sys
payload = json.loads(sys.argv[1])
for target, expected in payload["mounts"].items():
    actual = os.stat(target)
    if [actual.st_dev, actual.st_ino] != expected:
        raise RuntimeError("scratch namespace bind verification failed")
"""


@dataclass(frozen=True)
class Mount:
    target: Path
    filesystem: str
    device: tuple[int, int]
    mount_id: int


def _unescape(value: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)


def read_mountinfo() -> list[Mount]:
    """Read the current mount namespace, including bind mounts and escaped names."""
    try:
        mounts = []
        for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
            before, after = line.split(" - ", 1)
            fields, filesystem = before.split(), after.split()[0]
            major, minor = map(int, fields[2].split(":"))
            mounts.append(
                Mount(Path(_unescape(fields[4])), filesystem, (major, minor), int(fields[0]))
            )
        if not mounts:
            raise ValueError("empty mount table")
        return mounts
    except (OSError, ValueError, IndexError) as exc:
        raise GuardViolation("B28", "не удалось подтвердить файловую систему scratch") from exc


def absolute_path(value: Path) -> Path:
    value = Path(value)
    if not value.is_absolute() or value == Path("/"):
        raise GuardViolation("B10", "scratch требует абсолютный путь")
    safe_relative_name(str(value.relative_to("/")))
    return value


@contextmanager
def directory_fd(path: Path):
    """Open every component without following symlinks, including intermediate parents."""
    path = absolute_path(path)
    anchor = os.open("/", _DIRECTORY_FLAGS)
    parent = opened = None
    try:
        parent, name = open_parent_at(anchor, str(path.relative_to("/")))
        opened = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent)
        yield opened
    except OSError as exc:
        raise GuardViolation("B10", "каталог scratch недоступен или содержит ссылку") from exc
    finally:
        if opened is not None:
            os.close(opened)
        if parent is not None:
            os.close(parent)
        os.close(anchor)


def disk_mount(path: Path, *, expected_device: int | None = None) -> Mount:
    """Confirm the actual covering mount and its device, not a path-name heuristic."""
    try:
        with directory_fd(path) as fd:
            device = os.fstat(fd).st_dev
        candidates = [mount for mount in read_mountinfo() if path.is_relative_to(mount.target)]
        if not candidates:
            raise GuardViolation("B28", "mount scratch не подтверждён")
        mount = max(candidates, key=lambda item: (len(item.target.parts), item.mount_id))
        actual = (os.major(device), os.minor(device))
        if mount.device != actual or mount.filesystem not in DISK_FILESYSTEMS:
            raise GuardViolation("B28", "scratch требует подтверждённую дисковую файловую систему")
        if expected_device is not None and device != expected_device:
            raise GuardViolation("B28", "scratch должен находиться на основном диске workspace")
        free = statvfs(path)
        if not free.inodes_tracked:
            raise GuardViolation("B28", "не удалось подтвердить свободные inode scratch")
        require_free_space(
            path, need_bytes=MIN_FREE_BYTES, need_inodes=MIN_FREE_INODES, stat=statvfs
        )
        return mount
    except OSError as exc:
        raise GuardViolation("B28", "не удалось проверить место scratch") from exc


def identity(uid: int | None, gid: int | None) -> tuple[int, int]:
    uid = os.geteuid() if uid is None else uid
    gid = os.getegid() if gid is None else gid
    if any(type(value) is not int or value < 0 for value in (uid, gid)):
        raise GuardViolation("B10", "scratch требует числовые UID/GID")
    if os.geteuid() != 0 and (uid != os.geteuid() or gid != os.getegid()):
        raise GuardViolation("B10", "UID/GID scratch недоступны текущему процессу")
    return uid, gid


def operation_name(operation: str) -> str:
    safe_relative_name(operation)
    if "/" in operation or len(operation.encode("utf-8")) > 80:
        raise GuardViolation("B10", "операция scratch должна иметь короткое имя")
    return operation


@contextmanager
def allocation_parent(workspace: Path, root: Path | None):
    """Create only missing root components after filesystem and capacity checks."""
    workspace = absolute_path(workspace)
    base = absolute_path(root if root is not None else workspace / "scratch")
    if workspace.is_relative_to(base):
        raise GuardViolation("B10", "scratch root должен отличаться от workspace и его родителей")
    with directory_fd(workspace) as workspace_fd:
        device = os.fstat(workspace_fd).st_dev
    disk_mount(workspace, expected_device=device)
    missing = []
    existing = base
    while not existing.exists() and not existing.is_symlink():
        missing.append(existing.name)
        existing = existing.parent
    disk_mount(existing, expected_device=device)
    with directory_fd(existing) as existing_fd:
        current = os.dup(existing_fd)
        try:
            for name in reversed(missing):
                created = False
                try:
                    os.mkdir(name, mode=0o700, dir_fd=current)
                    created = True
                except FileExistsError:
                    pass
                next_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=current)
                os.close(current)
                current = next_fd
                if created:
                    os.fchmod(current, 0o700)
            opened = os.fstat(current)
            if opened.st_uid != os.geteuid() or stat.S_IMODE(opened.st_mode) & 0o022:
                raise GuardViolation("B10", "scratch root должен принадлежать текущему владельцу")
            disk_mount(base, expected_device=device)
            yield workspace, base, current
        except OSError as exc:
            raise GuardViolation("B10", "не удалось подготовить scratch root") from exc
        finally:
            os.close(current)


def validate_scratch(scratch) -> None:
    """Recheck directories before namespace or systemd use."""
    with directory_fd(scratch.workspace) as fd:
        device = os.fstat(fd).st_dev
    disk_mount(scratch.root, expected_device=device)
    for path in (scratch.root, scratch.tmp, scratch.var_tmp, scratch.tests, scratch.cache):
        with directory_fd(path) as fd:
            opened = os.fstat(fd)
            if (opened.st_uid, opened.st_gid, stat.S_IMODE(opened.st_mode)) != (
                scratch.uid,
                scratch.gid,
                0o700,
            ):
                raise GuardViolation("B10", "владелец или режим scratch изменены")
        disk_mount(path, expected_device=device)


def namespace_request(command: list[str], cwd: Path, pid_file: Path | None) -> None:
    if (
        not command
        or any(not isinstance(arg, str) or "\x00" in arg for arg in command)
        or not command[0]
    ):
        raise GuardViolation("B10", "scratch требует непустую команду argv")
    with directory_fd(cwd):
        pass
    if pid_file is not None:
        pid_file = absolute_path(pid_file)
        safe_relative_name(pid_file.name)
        with directory_fd(pid_file.parent):
            pass
        if pid_file.exists() or pid_file.is_symlink():
            raise GuardViolation("B10", "PID receipt scratch уже существует")


def git_exclude_path(workspace: Path) -> Path | None:
    """Return the local ignore path for a checkout, including linked worktrees."""
    import subprocess

    with directory_fd(workspace):
        pass
    if not (workspace / ".git").exists():
        return None
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(workspace),
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        path = absolute_path(Path(result.stdout.strip()) / "info/exclude")
        with directory_fd(path.parent):
            pass
        if path.is_symlink():
            raise GuardViolation("B10", "локальный exclude git содержит ссылку")
        return path
    except (OSError, subprocess.SubprocessError) as exc:
        raise GuardViolation("B10", "не удалось подготовить локальный exclude scratch") from exc


def canonical_root(workspace: Path, base_fd: int) -> None:
    """Authenticate scratch ownership before hiding any generated files in Git."""
    import fcntl
    import subprocess

    fcntl.flock(base_fd, fcntl.LOCK_EX)
    try:
        if (workspace / ".git").exists():
            result = subprocess.run(
                ["git", "-C", str(workspace), "ls-files", "-z", "--", "scratch"],
                capture_output=True,
                check=True,
                timeout=10,
            )
            if result.stdout:
                raise GuardViolation("B10", "scratch содержит отслеживаемые файлы владельца")
        name = ".swarm-scratch-root.json"
        expected = {"version": 1, "workspace": str(workspace), "allocator_uid": os.geteuid()}
        entries = os.listdir(base_fd)
        if name in entries:
            fd = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=base_fd
            )
            try:
                opened = os.fstat(fd)
                if (
                    not stat.S_ISREG(opened.st_mode)
                    or opened.st_uid != os.geteuid()
                    or opened.st_size > 4096
                ):
                    raise GuardViolation("B10", "маркер scratch root не подтверждён")
                with os.fdopen(os.dup(fd), encoding="utf-8") as stream:
                    if json.load(stream) != expected:
                        raise GuardViolation("B10", "маркер scratch root не подтверждён")
            finally:
                os.close(fd)
        elif entries:
            raise GuardViolation("B10", "scratch root содержит файлы владельца без маркера")
        else:
            fd = os.open(
                name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=base_fd
            )
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(expected, stream, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise GuardViolation("B10", "не удалось подтвердить принадлежность scratch root") from exc
    finally:
        fcntl.flock(base_fd, fcntl.LOCK_UN)


def managed_root(workspace: Path) -> bool:
    """Read-only provenance check used when copying a base workspace."""
    workspace = absolute_path(workspace)
    base = workspace / "scratch"
    if not base.exists() and not base.is_symlink():
        return False
    with directory_fd(workspace) as fd:
        device = os.fstat(fd).st_dev
    disk_mount(base, expected_device=device)
    with directory_fd(base) as fd:
        try:
            marker = os.open(".swarm-scratch-root.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        except FileNotFoundError:
            return False
        try:
            opened = os.fstat(marker)
            if not stat.S_ISREG(opened.st_mode) or opened.st_uid != os.geteuid() or opened.st_size > 4096:
                raise GuardViolation("B10", "маркер scratch root не подтверждён")
            with os.fdopen(os.dup(marker), encoding="utf-8") as stream:
                receipt = json.load(stream)
            if receipt != {"version": 1, "workspace": str(workspace), "allocator_uid": os.geteuid()}:
                raise GuardViolation("B10", "маркер scratch root не подтверждён")
            if (workspace / ".git").exists():
                import subprocess

                tracked = subprocess.run(["git", "-C", str(workspace), "ls-files", "-z", "--", "scratch"],
                                         capture_output=True, check=True, timeout=10)
                if tracked.stdout:
                    raise GuardViolation("B10", "scratch содержит отслеживаемые файлы владельца")
            return True
        except (OSError, ValueError) as exc:
            raise GuardViolation("B10", "маркер scratch root не подтверждён") from exc
        finally:
            os.close(marker)


def excludable_root(workspace: Path) -> None:
    base = workspace / "scratch"
    if base.exists() or base.is_symlink():
        if not managed_root(workspace):
            raise GuardViolation("B10", "scratch root не принадлежит allocator")
    import subprocess

    result = subprocess.run(["git", "-C", str(workspace), "ls-files", "-z", "--", "scratch"],
                            capture_output=True, check=True, timeout=10)
    if result.stdout:
        raise GuardViolation("B10", "scratch содержит отслеживаемые файлы владельца")


def copy_destination(source: Path, destination: Path) -> None:
    source, destination = absolute_path(source), absolute_path(destination)
    if destination.is_relative_to(source) or source.is_relative_to(destination):
        raise GuardViolation("B10", "копия workspace требует отдельный каталог")
    if destination.exists() or destination.is_symlink():
        raise GuardViolation("B10", "каталог копии workspace уже существует")
    with directory_fd(source):
        pass
    with directory_fd(destination.parent):
        pass
    disk_mount(destination.parent)


def require_bwrap() -> str:
    import shutil

    executable = shutil.which("bwrap")
    if executable is None:
        raise GuardViolation("B28", "для namespace scratch требуется bubblewrap (bwrap)")
    return executable
