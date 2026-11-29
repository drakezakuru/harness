"""Stdlib-only per-operation disk scratch for host QA and namespace launchers.

Cold imports have no side effects. See dontdo.guards.swarm_scratch for validation.
A full-root bind preserves existing host access; this is temp placement, not a security sandbox.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from dontdo.guards import swarm_scratch as guard
from dontdo.guards.base import GuardViolation

# Fixed code, argv-only payload: paths and target arguments are never shell source.
# Mount verification precedes the receipt; exec preserves its PID and process group.
_NAMESPACE_EXEC = (
    guard.NAMESPACE_CHECK
    + r"""
command = payload["command"]
executable = shutil.which(command[0])
if executable is None:
    raise RuntimeError("scratch target executable unavailable")
pid_file = payload["pid_file"]
receipt_fd = None
if pid_file:
    receipt_fd = os.open(pid_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    os.write(receipt_fd, (str(os.getpid()) + "\n").encode("ascii"))
    os.fsync(receipt_fd)
try:
    os.execvpe(executable, command, os.environ)
except BaseException:
    if receipt_fd is not None:
        opened, current = os.fstat(receipt_fd), os.lstat(pid_file)
        if (opened.st_dev, opened.st_ino) == (current.st_dev, current.st_ino):
            os.unlink(pid_file)
    raise
"""
)


@dataclass(frozen=True)
class Scratch:
    workspace: Path
    root: Path
    tmp: Path
    var_tmp: Path
    tests: Path
    cache: Path
    operation: str
    uid: int
    gid: int

    def host_env(self, existing: Mapping[str, str] | None = None) -> dict[str, str]:
        """Environment-only host placement; literal /tmp still needs namespace_argv."""
        env = dict(os.environ if existing is None else existing)
        env.update(
            TMPDIR=str(self.tmp),
            TMP=str(self.tmp),
            TEMP=str(self.tmp),
            XDG_CACHE_HOME=str(self.cache),
            PYTEST_DEBUG_TEMPROOT=str(self.tests),
        )
        return env

    def namespace_env(self, existing: Mapping[str, str] | None = None) -> dict[str, str]:
        env = self.host_env(existing)
        env.update(
            TMPDIR="/tmp",
            TMP="/tmp",
            TEMP="/tmp",
            XDG_CACHE_HOME="/tmp/.cache",
            PYTEST_DEBUG_TEMPROOT=str(self.namespace_tests),
        )
        return env

    @property
    def namespace_tests(self) -> Path:
        return Path("/var/tmp/tests")

    @property
    def namespace_binds(self) -> list[tuple[Path, Path]]:
        return [
            (self.tmp, Path("/tmp")),
            (self.var_tmp, Path("/var/tmp")),
            (self.cache, Path("/tmp/.cache")),
            (self.tests, self.namespace_tests),
        ]

    def bind_properties(self) -> list[str]:
        """Properties for an independently configured systemd transient unit."""
        guard.validate_scratch(self)
        return [f"BindPaths={source}:{target}" for source, target in self.namespace_binds]

    def namespace_argv(
        self, command: list[str], cwd: Path, pid_file: Path | None = None,
        *, die_with_parent: bool = True,
    ) -> list[str]:
        """Build bubblewrap argv; bwrap's PID is not the target PID receipt.

        No PID namespace is created. The receipt is the helper/target host PID,
        written after bind verification and removed on exec failure. Supervisors
        must still verify target liveness and executable after observing it.
        """
        guard.validate_scratch(self)
        guard.namespace_request(command, cwd, pid_file)
        executable = guard.require_bwrap()
        payload = {
            "command": list(command),
            "pid_file": str(pid_file) if pid_file is not None else None,
            "mounts": {
                target: [path.stat().st_dev, path.stat().st_ino]
                for path, target_path in self.namespace_binds
                for target in (str(target_path),)
            },
        }
        argv = [executable]
        if die_with_parent:
            argv.append("--die-with-parent")
        argv.extend(["--bind", "/", "/"])
        for source, target in self.namespace_binds:
            argv.extend(["--bind", str(source), str(target)])
        argv.extend(["--chdir", str(cwd)])
        for key, value in self.namespace_env({}).items():
            argv.extend(["--setenv", key, value])
        argv.extend(["--", sys.executable, "-I", "-c", _NAMESPACE_EXEC, json.dumps(payload)])
        return argv

    def as_dict(self) -> dict:
        return {
            "workspace": str(self.workspace),
            "root": str(self.root),
            "tmp": str(self.tmp),
            "var_tmp": str(self.var_tmp),
            "tests": str(self.tests),
            "cache": str(self.cache),
            "operation": self.operation,
            "uid": self.uid,
            "gid": self.gid,
            "host_env": self.host_env({}),
            "namespace_env": self.namespace_env({}),
            "bind_properties": self.bind_properties(),
        }


def workspace_for(cwd: Path) -> Path:
    """Select the nearest checkout root, or cwd for non-Git workspaces."""
    cwd = guard.absolute_path(cwd)
    with guard.directory_fd(cwd):
        pass
    return next((path for path in (cwd, *cwd.parents) if (path / ".git").exists()), cwd)


def exclude_from_git(workspace: Path) -> bool:
    """Append the canonical scratch ignore to local Git metadata, preserving content.

    No global config or tracked ignore is changed. Explicit roots outside the
    workspace need no exclusion. Linked worktrees use Git's own metadata path.
    """
    path = guard.git_exclude_path(workspace)
    if path is None:
        return False
    guard.excludable_root(workspace)
    import fcntl

    with guard.directory_fd(path.parent) as parent:
        fd = os.open(
            path.name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=parent
        )
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with os.fdopen(os.dup(fd), "r+", encoding="utf-8") as stream:
            existing = stream.read()
            if "/scratch/" not in existing.splitlines():
                stream.seek(0, os.SEEK_END)
                stream.write(
                    ("\n" if existing and not existing.endswith("\n") else "") + "/scratch/\n"
                )
                stream.flush()
                os.fsync(stream.fileno())
    finally:
        os.close(fd)
    return True


def copy_base(source: Path, destination: Path) -> None:
    """Copy a base with cp -a metadata semantics, omitting only proven managed scratch."""
    import subprocess

    guard.copy_destination(source, destination)
    omit_scratch = guard.managed_root(source)
    destination.mkdir(mode=0o700)
    for entry in source.iterdir():
        if entry.name == "scratch" and omit_scratch:
            continue
        subprocess.run(["cp", "-a", "--", str(entry), str(destination / entry.name)], check=True)
    metadata = source.stat()
    destination.chmod(metadata.st_mode & 0o7777)
    if os.geteuid() == 0:
        os.chown(destination, metadata.st_uid, metadata.st_gid)
    os.utime(destination, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))


def allocate(
    workspace: Path,
    *,
    root: Path | None = None,
    uid: int | None = None,
    gid: int | None = None,
    operation: str = "run",
) -> Scratch:
    """Allocate a fresh operation under root (default workspace/scratch).

    `root` is the allocation parent, never a reusable operation directory.
    Directories are retained for diagnostics; cleanup is a supervisor concern.
    Ownership arguments select directory ownership, not execution credentials.
    """
    uid, gid = guard.identity(uid, gid)
    operation = guard.operation_name(operation)
    with guard.allocation_parent(workspace, root) as (workspace, base, parent):
        if base == workspace / "scratch":
            guard.canonical_root(workspace, parent)
            exclude_from_git(workspace)
        name = f"{operation}-{uuid.uuid4().hex}"
        os.mkdir(name, mode=0o700, dir_fd=parent)
        fd = os.open(
            name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent
        )
        try:
            # Own all files before handing the operation directory to a selected user.
            for child in ("tmp", "var-tmp", "tests", "cache"):
                os.mkdir(child, mode=0o700, dir_fd=fd)
                child_fd = os.open(child, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    os.fchmod(child_fd, 0o700)
                    if (uid, gid) != (os.geteuid(), os.getegid()):
                        os.fchown(child_fd, uid, gid)
                finally:
                    os.close(child_fd)
            location = base / name
            scratch = Scratch(
                workspace,
                location,
                location / "tmp",
                location / "var-tmp",
                location / "tests",
                location / "cache",
                operation,
                uid,
                gid,
            )
            mount = guard.disk_mount(location)
            receipt = {
                "version": 1,
                "operation": operation,
                "root": str(location),
                "workspace": str(workspace),
                "uid": uid,
                "gid": gid,
                "created_at": datetime.now(UTC).isoformat(),
                "allocator_pid": os.getpid(),
                "filesystem": mount.filesystem,
                "mount": str(mount.target),
                "device": list(mount.device),
            }
            receipt_fd = os.open(
                ".swarm-scratch.json",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=fd,
            )
            with os.fdopen(receipt_fd, "w", encoding="utf-8") as stream:
                json.dump(receipt, stream, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
                if (uid, gid) != (os.geteuid(), os.getegid()):
                    os.fchown(stream.fileno(), uid, gid)
            os.fchmod(fd, 0o700)
            if (uid, gid) != (os.geteuid(), os.getegid()):
                os.fchown(fd, uid, gid)
        finally:
            os.close(fd)
    return scratch


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Per-operation disk scratch and real /tmp namespace binds"
    )
    subcommands = parser.add_subparsers(dest="action", required=True)
    for action in ("prepare", "run"):
        command_parser = subcommands.add_parser(action)
        command_parser.add_argument("--workspace", type=Path, required=True)
        command_parser.add_argument("--operation", default="run")
        command_parser.add_argument("--root", type=Path)
        command_parser.add_argument("--uid", type=int)
        command_parser.add_argument("--gid", type=int)
        if action == "run":
            command_parser.add_argument("--pid-file", type=Path)
            command_parser.add_argument("--detached", action="store_true", help="Retain launch after its caller exits; supervisor owns cleanup")
            command_parser.add_argument("command", nargs=argparse.REMAINDER)
    terminate_parser = subcommands.add_parser(
        "terminate", help="Stop an owned launch process group"
    )
    terminate_parser.add_argument("--launcher-pid", required=True, type=int)
    terminate_parser.add_argument("--target-pid", type=int)
    terminate_parser.add_argument("--workspace", required=True, type=Path)
    terminate_parser.add_argument("--grace-seconds", type=float, default=1.0)
    terminate_parser.add_argument("--expected-start-ticks", type=int)
    copy_parser = subcommands.add_parser("copy-base", help="Copy a base without its managed runtime scratch")
    copy_parser.add_argument("--source", type=Path, required=True)
    copy_parser.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.action == "copy-base":
            copy_base(args.source, args.destination)
            return 0
        if args.action == "terminate":
            from dontdo.guards.process_group import terminate_owned

            result = terminate_owned(
                args.launcher_pid,
                target_pid=args.target_pid,
                workspace=args.workspace,
                grace_seconds=args.grace_seconds,
                expected_start_ticks=args.expected_start_ticks,
            )
            print(json.dumps(result, sort_keys=True))
            return 0 if result.get("confirmed") else 1
        if args.action == "run":
            command = args.command[1:] if args.command[:1] == ["--"] else args.command
            guard.namespace_request(command, args.workspace, args.pid_file)
            guard.require_bwrap()
        scratch = allocate(
            args.workspace, root=args.root, uid=args.uid, gid=args.gid, operation=args.operation
        )
        if args.action == "prepare":
            print(json.dumps(scratch.as_dict(), sort_keys=True))
            return 0
        command = scratch.namespace_argv(command, args.workspace, args.pid_file,
                                         die_with_parent=not args.detached)
        os.execvpe(command[0], command, os.environ)
    except (GuardViolation, OSError) as exc:
        message = (
            str(exc)
            if isinstance(exc, GuardViolation)
            else "scratch operation failed; check filesystem and permissions"
        )
        print(f"swarm-scratch: {message}", file=sys.stderr)
        return 125
    return 125


if __name__ == "__main__":
    raise SystemExit(main())
