"""Linux & cross-platform sandbox builders and fail-closed runners (`H08-S04-06`, `H08-S09-02`, `H08-S09-03`, `H08-S10-13`).

Pure Python standard library implementation providing:
1. Transient systemd user scope launcher (`build_systemd_scope_argv`, `is_systemd_user_available`).
2. `bwrap` command builder with `privateLoopback` mode, credential masking (`--ro-bind /dev/null`),
   `/etc/resolv.conf` symlink target directory resolution for `--tmpfs /run`, and seccomp profile pairing.
3. Read-only `git-common-dir` mounting (`resolve_git_dirs`) and CoW overlay mode with mandatory
   pre-commit change preview (`OverlayChangePreview`, `inspect_overlay_changes`, `commit_overlay_changes`).
4. Fail-closed `ExecSandboxRunner` (`SandboxUnavailable`) with isolated `bwrap` + seccomp (Linux) /
   `sandbox-exec` (macOS) and pre-flight `O_NOFOLLOW` + `(st_dev, st_ino)` + hardlink rejection checks.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .port import ToolError
from .seccomp_bpf import SeccompProfileName, compile_seccomp_bpf

# ---------------------------------------------------------------------------
# H08-S04-06: Transient systemd user scope
# ---------------------------------------------------------------------------


def is_systemd_user_available(
    *,
    platform_name: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    runner: Callable[[Sequence[str]], subprocess.CompletedProcess[Any]] | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True if a Linux user systemd manager and ``systemd-run`` are available."""
    plat = sys.platform if platform_name is None else platform_name
    if not plat.startswith("linux"):
        return False

    systemd_run_bin = which("systemd-run")
    if not systemd_run_bin:
        return False

    if runner is not None:
        try:
            proc = runner([systemd_run_bin, "--user", "--version"])
            return getattr(proc, "returncode", 1) == 0
        except OSError:
            return False

    env_map = os.environ if env is None else env
    runtime_dir = env_map.get("XDG_RUNTIME_DIR")
    if not runtime_dir and hasattr(os, "getuid"):
        runtime_dir = f"/run/user/{os.getuid()}"
    if not runtime_dir:
        return False

    systemd_dir = Path(runtime_dir) / "systemd"
    return systemd_dir.is_dir()


def build_systemd_scope_argv(
    argv: Sequence[str],
    *,
    unit_name: str | None = None,
    description: str | None = None,
    slice_name: str | None = None,
    systemd_run_bin: str = "systemd-run",
    extra_properties: Mapping[str, str] | None = None,
) -> list[str]:
    """Wrap ``argv`` in a transient systemd user scope for full descendant cgroup termination."""
    cmd = list(argv)
    if not cmd or any(not isinstance(a, str) or not a for a in cmd):
        raise ValueError("argv must be a non-empty sequence of non-empty strings")

    result: list[str] = [
        systemd_run_bin,
        "--user",
        "--scope",
        "-p",
        "KillMode=control-group",
        "-p",
        "CollectMode=inactive-or-failed",
    ]
    if unit_name:
        result.extend(["--unit", str(unit_name)])
    if description:
        result.extend(["--description", str(description)])
    if slice_name:
        result.extend(["--slice", str(slice_name)])
    if extra_properties:
        for key in sorted(extra_properties):
            result.extend(["-p", f"{key}={extra_properties[key]}"])
    result.append("--")
    result.extend(cmd)
    return result


# ---------------------------------------------------------------------------
# H08-S09-02 & H08-S09-03: bwrap privateLoopback, credential masking,
# resolv.conf target binding, git-common-dir read-only, CoW overlay preview
# ---------------------------------------------------------------------------

DEFAULT_HOME_CREDENTIAL_PATHS: tuple[str, ...] = (
    ".ssh",
    ".netrc",
    ".aws/credentials",
    ".git-credentials",
    ".gnupg",
    ".kube/config",
    ".docker/config.json",
    ".npmrc",
    ".pypirc",
)

DEFAULT_WORKSPACE_CREDENTIAL_FILES: tuple[str, ...] = (
    ".env",
    ".env.local",
    ".env.production",
    ".env.development",
)


@dataclass(frozen=True)
class GitDirInfo:
    """Resolved Git metadata directories for read-only sandbox mounting (`H08-S09-03`)."""

    workspace: Path
    dot_git: Path
    git_dir: Path
    git_common_dir: Path
    is_worktree: bool
    readonly_paths: tuple[Path, ...]


def resolve_git_dirs(workspace: str | os.PathLike[str]) -> GitDirInfo | None:
    """Resolve `.git`, `git-dir`, and `git-common-dir` (supporting git worktrees)."""
    ws = Path(os.path.realpath(workspace))
    dot_git = ws / ".git"
    if not dot_git.exists() and not dot_git.is_symlink():
        return None

    is_worktree = False
    if dot_git.is_file():
        try:
            content = dot_git.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        gitdir_raw: str | None = None
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith("gitdir:"):
                gitdir_raw = stripped.split(":", 1)[1].strip()
                break
        if not gitdir_raw:
            return None
        candidate = Path(gitdir_raw)
        git_dir = candidate if candidate.is_absolute() else (ws / candidate)
        git_dir = Path(os.path.realpath(git_dir))
        is_worktree = True
    elif dot_git.is_dir():
        git_dir = Path(os.path.realpath(dot_git))
    else:
        return None

    commondir_file = git_dir / "commondir"
    if commondir_file.is_file():
        try:
            common_raw = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            common_raw = ""
        if common_raw:
            common_path = Path(common_raw)
            git_common_dir = common_path if common_path.is_absolute() else (git_dir / common_path)
            git_common_dir = Path(os.path.realpath(git_common_dir))
            is_worktree = True
        else:
            git_common_dir = git_dir
    else:
        git_common_dir = git_dir

    ordered: list[Path] = []
    seen: set[str] = set()
    for path in (dot_git, git_dir, git_common_dir):
        key = str(path)
        if key not in seen and path.exists():
            seen.add(key)
            ordered.append(path)

    return GitDirInfo(
        workspace=ws,
        dot_git=dot_git,
        git_dir=git_dir,
        git_common_dir=git_common_dir,
        is_worktree=is_worktree,
        readonly_paths=tuple(ordered),
    )


def resolve_resolv_conf_bind_args(
    resolv_conf: str | os.PathLike[str] = "/etc/resolv.conf",
) -> list[str]:
    """Auto-resolve `/etc/resolv.conf` symlink target and return `--ro-bind <dir> <dir>`."""
    rc_path = Path(resolv_conf)
    if not os.path.islink(rc_path):
        return []
    try:
        raw_target = os.readlink(rc_path)
    except OSError:
        return []
    target = Path(raw_target)
    if not target.is_absolute():
        target = Path(os.path.normpath(str(rc_path.parent / target)))
    else:
        target = Path(os.path.normpath(str(target)))
    target_dir = target.parent
    return ["--ro-bind", str(target_dir), str(target_dir)]


def collect_credential_mask_args(
    workspace: str | os.PathLike[str],
    *,
    home: str | os.PathLike[str] | None = None,
    extra_paths: Sequence[str | os.PathLike[str]] = (),
) -> list[str]:
    """Return `bwrap` mount args masking present private credential files/directories.

    Regular files are masked with ``--ro-bind /dev/null <path>``.
    Directories (such as ``~/.ssh``) are masked with ``--tmpfs <path>``.
    """
    ws = Path(os.path.realpath(workspace))
    home_dir = Path(os.path.realpath(home)) if home is not None else Path.home()

    candidates: list[Path] = []
    for rel in DEFAULT_HOME_CREDENTIAL_PATHS:
        candidates.append(home_dir / rel)
    for rel in DEFAULT_WORKSPACE_CREDENTIAL_FILES:
        candidates.append(ws / rel)
    for extra in extra_paths:
        candidates.append(Path(extra))

    args: list[str] = []
    seen: set[str] = set()
    for path in candidates:
        key = str(path)
        if key in seen:
            continue
        try:
            os.lstat(path)
        except OSError:
            continue
        seen.add(key)
        if path.is_dir():
            args.extend(["--tmpfs", key])
        else:
            args.extend(["--ro-bind", "/dev/null", key])
    return args


@dataclass(frozen=True)
class BwrapConfig:
    """Configuration for building `bwrap` sandbox invocations."""

    workspace: Path
    private_loopback: bool = False
    mount_private_run: bool = False
    mask_credentials: bool = True
    git_read_only: bool = False
    overlay_upper: Path | None = None
    overlay_work: Path | None = None
    seccomp_fd: int | None = None
    home: Path | None = None
    resolv_conf: Path = Path("/etc/resolv.conf")
    bwrap_bin: str = "bwrap"
    extra_credential_paths: tuple[Path, ...] = ()
    isolated_root: bool = False

    @property
    def privateLoopback(self) -> bool:
        return self.private_loopback


def seccomp_profile_for_bwrap(config: BwrapConfig) -> SeccompProfileName:
    """Return the seccomp-BPF profile paired with this `bwrap` configuration."""
    return "private_loopback" if config.private_loopback else "no_network"


def build_bwrap_argv(argv: Sequence[str], config: BwrapConfig) -> list[str]:
    """Build a deterministic `bwrap` command line for ``config`` and ``argv``."""
    cmd = list(argv)
    if not cmd or any(not isinstance(a, str) or not a for a in cmd):
        raise ValueError("argv must be a non-empty sequence of non-empty strings")

    ws = Path(os.path.realpath(config.workspace))
    result: list[str] = [
        config.bwrap_bin,
        "--die-with-parent",
        "--unshare-pid",
        "--unshare-uts",
        "--unshare-ipc",
        "--unshare-net",
    ]
    if config.isolated_root:
        if ws == Path("/") or any(ws == Path(p) or ws.is_relative_to(p) for p in (
            "/usr", "/bin", "/sbin", "/etc", "/lib", "/lib64", "/proc", "/dev", "/sys",
        )):
            raise SandboxUnavailable("workspace overlaps sandbox runtime")
        result.extend(["--new-session", "--clearenv", "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin",
                       "--setenv", "HOME", "/tmp", "--tmpfs", "/tmp"])
        for directory in ("/bin", "/sbin", "/lib", "/lib64", "/usr/bin", "/usr/sbin",
                          "/usr/lib", "/usr/lib64", "/usr/share", "/usr/local/bin", "/usr/local/lib"):
            if Path(directory).is_dir():
                result.extend(["--ro-bind", directory, directory])
        if os.path.isfile("/etc/ld.so.cache"):
            result.extend(["--ro-bind", "/etc/ld.so.cache", "/etc/ld.so.cache"])
    else:
        result.extend(["--ro-bind", "/", "/"])
    result.extend(["--dev", "/dev", "--proc", "/proc"])

    if config.mount_private_run or config.private_loopback:
        result.extend(["--tmpfs", "/run"])
        result.extend(resolve_resolv_conf_bind_args(config.resolv_conf))

    if config.overlay_upper is not None or config.overlay_work is not None:
        if config.overlay_upper is None or config.overlay_work is None:
            raise ValueError("both overlay_upper and overlay_work must be set for CoW overlay mode")
        result.extend([
            "--overlay-src",
            str(ws),
            "--overlay",
            str(config.overlay_upper),
            str(config.overlay_work),
            str(ws),
        ])
    else:
        result.extend(["--bind", str(ws), str(ws)])

    if config.git_read_only:
        git_info = resolve_git_dirs(ws)
        if git_info is not None:
            for ro_path in git_info.readonly_paths:
                result.extend(["--ro-bind", str(ro_path), str(ro_path)])

    if config.isolated_root:
        for path in config.extra_credential_paths:
            if path.is_symlink():
                raise SandboxUnavailable("symlinked workspace credential path")
            if path.is_dir():
                result.extend(["--tmpfs", str(path)])
            elif path.is_file():
                result.extend(["--ro-bind", "/dev/null", str(path)])
    elif config.mask_credentials:
        result.extend(
            collect_credential_mask_args(
                ws,
                home=config.home,
                extra_paths=config.extra_credential_paths,
            )
        )

    if config.seccomp_fd is not None:
        result.extend(["--seccomp", str(int(config.seccomp_fd))])

    result.extend(["--chdir", str(ws), "--"])
    result.extend(cmd)
    return result


# ---------------------------------------------------------------------------
# H08-S09-03: CoW Overlay change preview & gated commit
# ---------------------------------------------------------------------------

OverlayChangeKind = Literal["A", "M", "D", "R"]
_WHITEOUT_PREFIX = ".wh."
_OPAQUE_MARKER = ".wh..wh..opq"


class OverlayCommitError(ToolError):
    """Raised when committing CoW overlay changes is blocked by unacknowledged D/R entries."""


@dataclass(frozen=True)
class OverlayChangeEntry:
    """Single pending CoW overlay filesystem change."""

    rel_path: str
    kind: OverlayChangeKind
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"rel_path": self.rel_path, "kind": self.kind, "detail": self.detail}


@dataclass(frozen=True)
class OverlayChangePreview:
    """Mandatory pre-commit change preview for CoW overlay workspaces (`H08-S09-03`)."""

    lower_dir: Path
    upper_dir: Path
    entries: tuple[OverlayChangeEntry, ...]

    @property
    def additions(self) -> tuple[str, ...]:
        return tuple(e.rel_path for e in self.entries if e.kind == "A")

    @property
    def modifications(self) -> tuple[str, ...]:
        return tuple(e.rel_path for e in self.entries if e.kind == "M")

    @property
    def deletions(self) -> tuple[str, ...]:
        return tuple(e.rel_path for e in self.entries if e.kind == "D")

    @property
    def replacements(self) -> tuple[str, ...]:
        return tuple(e.rel_path for e in self.entries if e.kind == "R")

    @property
    def has_destructive_changes(self) -> bool:
        return bool(self.deletions or self.replacements)

    def format_summary(self) -> str:
        if not self.entries:
            return "OverlayChangePreview: no pending changes"
        lines = [f"{entry.kind} {entry.rel_path}" for entry in self.entries]
        return "\n".join(lines)

    def as_dict(self) -> dict[str, Any]:
        return {
            "lower_dir": str(self.lower_dir),
            "upper_dir": str(self.upper_dir),
            "additions": list(self.additions),
            "modifications": list(self.modifications),
            "deletions": list(self.deletions),
            "replacements": list(self.replacements),
            "has_destructive_changes": self.has_destructive_changes,
            "entries": [e.as_dict() for e in self.entries],
        }


def _is_overlay_whiteout_chr(st: os.stat_result) -> bool:
    return stat.S_ISCHR(st.st_mode) and os.major(st.st_rdev) == 0 and os.minor(st.st_rdev) == 0


def _is_overlay_opaque_dir(path: Path) -> bool:
    if (path / _OPAQUE_MARKER).exists():
        return True
    if hasattr(os, "getxattr"):
        for attr in ("trusted.overlay.opaque", "user.overlay.opaque"):
            try:
                val = os.getxattr(path, attr, follow_symlinks=False)
                if val == b"y":
                    return True
            except OSError:
                continue
    return False


def inspect_overlay_changes(
    lower_dir: str | os.PathLike[str],
    upper_dir: str | os.PathLike[str],
) -> OverlayChangePreview:
    """Inspect an overlay upper directory against ``lower_dir`` and classify A/M/D/R changes."""
    lower = Path(os.path.realpath(lower_dir))
    upper = Path(os.path.realpath(upper_dir))
    entries: list[OverlayChangeEntry] = []

    if not upper.is_dir():
        return OverlayChangePreview(lower_dir=lower, upper_dir=upper, entries=())

    def _walk(rel_dir: Path) -> None:
        cur_upper = upper / rel_dir
        try:
            names = sorted(os.listdir(cur_upper))
        except OSError:
            return

        for name in names:
            if name == _OPAQUE_MARKER:
                continue
            child_rel = rel_dir / name if str(rel_dir) != "." else Path(name)
            up_path = upper / child_rel
            try:
                up_st = os.lstat(up_path)
            except OSError:
                continue

            # OverlayFS char(0,0) whiteout or userland `.wh.<name>` deletion marker
            if _is_overlay_whiteout_chr(up_st):
                entries.append(OverlayChangeEntry(child_rel.as_posix(), "D", "overlayfs whiteout"))
                continue
            if name.startswith(_WHITEOUT_PREFIX):
                target_name = name[len(_WHITEOUT_PREFIX):]
                if target_name and not target_name.startswith(".wh."):
                    target_rel = rel_dir / target_name if str(rel_dir) != "." else Path(target_name)
                    entries.append(OverlayChangeEntry(target_rel.as_posix(), "D", "whiteout marker"))
                continue

            low_path = lower / child_rel
            try:
                low_st = os.lstat(low_path)
                low_exists = True
            except OSError:
                low_st = None
                low_exists = False

            _check_overlay_link(lower, child_rel, up_path)
            up_is_dir = stat.S_ISDIR(up_st.st_mode)
            low_is_dir = low_exists and low_st is not None and stat.S_ISDIR(low_st.st_mode)

            if up_is_dir:
                if low_exists and not low_is_dir:
                    entries.append(OverlayChangeEntry(child_rel.as_posix(), "R", "file replaced by directory"))
                    _walk(child_rel)
                elif low_is_dir and _is_overlay_opaque_dir(up_path):
                    entries.append(OverlayChangeEntry(child_rel.as_posix(), "R", "opaque directory replacement"))
                    _walk(child_rel)
                else:
                    if not low_exists:
                        entries.append(OverlayChangeEntry(child_rel.as_posix(), "A", "directory added"))
                    _walk(child_rel)
            else:
                if low_is_dir:
                    entries.append(OverlayChangeEntry(child_rel.as_posix(), "R", "directory replaced by file"))
                elif low_exists and low_st is not None and (
                    stat.S_ISLNK(up_st.st_mode) or stat.S_ISLNK(low_st.st_mode)
                ):
                    entries.append(OverlayChangeEntry(child_rel.as_posix(), "R", "symlink replacement"))
                elif low_exists:
                    entries.append(OverlayChangeEntry(child_rel.as_posix(), "M", "file modified"))
                else:
                    entries.append(OverlayChangeEntry(child_rel.as_posix(), "A", "file added"))

    _walk(Path("."))
    entries.sort(key=lambda e: (e.rel_path, e.kind))
    return OverlayChangePreview(lower_dir=lower, upper_dir=upper, entries=tuple(entries))


def commit_overlay_changes(
    preview: OverlayChangePreview,
    *,
    acknowledge_deletions: bool = False,
    acknowledge_replacements: bool = False,
    acknowledged_paths: Collection[str] | None = None,
) -> list[str]:
    """Apply overlay changes to ``preview.lower_dir`` only after destructive D/R changes are acknowledged."""
    ack_set = set(acknowledged_paths or ())
    unacked_d = [] if acknowledge_deletions else [p for p in preview.deletions if p not in ack_set]
    unacked_r = [] if acknowledge_replacements else [p for p in preview.replacements if p not in ack_set]

    if unacked_d or unacked_r:
        parts: list[str] = []
        if unacked_d:
            parts.append(f"unacknowledged deletions (D): {', '.join(unacked_d)}")
        if unacked_r:
            parts.append(f"unacknowledged replacements (R): {', '.join(unacked_r)}")
        raise OverlayCommitError(
            "overlay commit refused before acknowledgement: " + "; ".join(parts)
        )

    for entry in preview.entries:
        rel = Path(entry.rel_path)
        if not rel.parts or rel.is_absolute() or ".." in rel.parts:
            raise OverlayCommitError("invalid overlay change path")
        if entry.kind != "D":
            _check_overlay_link(preview.lower_dir, rel, preview.upper_dir / rel)
    applied: list[str] = []
    for entry in preview.entries:
        rel = Path(entry.rel_path)
        try:
            with ExitStack() as stack:
                dst_fd = _overlay_parent_fd(stack, preview.lower_dir, rel)
                name = rel.name
                if entry.kind in ("D", "R"):
                    try:
                        st = os.stat(name, dir_fd=dst_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        if stat.S_ISDIR(st.st_mode):
                            if not shutil.rmtree.avoids_symlink_attacks:
                                raise OverlayCommitError("safe directory removal unavailable")
                            shutil.rmtree(name, dir_fd=dst_fd)
                        else:
                            os.unlink(name, dir_fd=dst_fd)
                if entry.kind != "D":
                    src_fd = _overlay_parent_fd(stack, preview.upper_dir, rel)
                    src_st = os.stat(name, dir_fd=src_fd, follow_symlinks=False)
                    if stat.S_ISDIR(src_st.st_mode):
                        try:
                            os.mkdir(name, dir_fd=dst_fd)
                        except FileExistsError:
                            fd = _open_dir_nofollow(Path(name), dir_fd=dst_fd)
                            os.close(fd)
                    elif stat.S_ISLNK(src_st.st_mode):
                        target = os.readlink(name, dir_fd=src_fd)
                        _check_overlay_target(preview.lower_dir, rel, target)
                        # Existing links or files must be explicitly replaced.
                        os.symlink(target, name, dir_fd=dst_fd)
                    elif stat.S_ISREG(src_st.st_mode):
                        flags = os.O_NOFOLLOW | os.O_NONBLOCK
                        src = os.open(name, os.O_RDONLY | flags, dir_fd=src_fd)
                        with os.fdopen(src, "rb") as inp:
                            if not stat.S_ISREG(os.fstat(inp.fileno()).st_mode):
                                raise OverlayCommitError("not a regular overlay source")
                            # Copy into a fresh inode and atomically publish within dst_fd.
                            tmp = ".sq-overlay-" + os.urandom(12).hex()
                            out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | flags,
                                          src_st.st_mode & 0o777, dir_fd=dst_fd)
                            try:
                                with os.fdopen(out, "wb") as fh:
                                    shutil.copyfileobj(inp, fh)
                                os.replace(tmp, name, src_dir_fd=dst_fd, dst_dir_fd=dst_fd)
                            finally:
                                try:
                                    os.unlink(tmp, dir_fd=dst_fd)
                                except FileNotFoundError:
                                    pass
                    else:
                        raise OverlayCommitError("unsupported overlay file type")
        except (OSError, ValueError) as exc:
            raise OverlayCommitError(f"unsafe or unavailable overlay path: {rel}") from exc
        applied.append(entry.rel_path)
    return applied


def _overlay_parent_fd(stack: ExitStack, root: Path, rel: Path) -> int:
    fd = _open_dir_nofollow(root)
    stack.callback(os.close, fd)
    for part in rel.parts[:-1]:
        fd = _open_dir_nofollow(Path(part), dir_fd=fd)
        stack.callback(os.close, fd)
    return fd


def _check_overlay_target(root: Path, rel: Path, target: str) -> None:
    link = Path(target)
    if link.is_absolute() or ".." in link.parts:
        raise OverlayCommitError(f"unsafe overlay symlink target: {rel}")
    try:
        (root / rel.parent / link).resolve().relative_to(root.resolve())
    except (RuntimeError, ValueError, OSError) as exc:
        raise OverlayCommitError(f"escaping overlay symlink: {rel}") from exc


def _check_overlay_link(root: Path, rel: Path, src: Path) -> None:
    if src.is_symlink():
        _check_overlay_target(root, rel, os.readlink(src))


# ---------------------------------------------------------------------------
# H08-S10-13: Fail-closed exec_sandbox runner (unshare+Landlock / sandbox-exec)
# ---------------------------------------------------------------------------


class SandboxUnavailable(ToolError):
    """Fail-closed error raised when required sandbox isolation is unavailable."""


@dataclass(frozen=True)
class RootIdentity:
    """Verified filesystem identity of a sandboxed verification root."""

    path: Path
    st_dev: int
    st_ino: int
    checked_files: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "st_dev": self.st_dev,
            "st_ino": self.st_ino,
            "checked_files": self.checked_files,
        }


def _open_dir_nofollow(path: Path, *, dir_fd: int | None = None) -> int:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    return os.open(str(path), flags, dir_fd=dir_fd)


def verify_sandbox_root(
    root: str | os.PathLike[str],
    *,
    reject_hardlinks: bool = True,
) -> RootIdentity:
    """Pre-flight root verification using `O_NOFOLLOW`, `(st_dev, st_ino)`, and hardlink rejection."""
    root_path = Path(root)
    try:
        root_fd = _open_dir_nofollow(root_path)
    except OSError as exc:
        raise SandboxUnavailable(
            f"sandbox root verification failed (O_NOFOLLOW/dir check) for {root_path}: {exc}"
        ) from exc

    checked_files = 0

    def scan(fd: int, relative: Path) -> None:
        nonlocal checked_files
        for name in os.listdir(fd):
            child = relative / name
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(st.st_mode):
                nested = _open_dir_nofollow(Path(name), dir_fd=fd)
                try:
                    actual = os.fstat(nested)
                    if (st.st_dev, st.st_ino) != (actual.st_dev, actual.st_ino):
                        raise SandboxUnavailable(f"sandbox directory changed while scanning: {child}")
                    scan(nested, child)
                finally:
                    os.close(nested)
            elif stat.S_ISREG(st.st_mode):
                checked_files += 1
                if reject_hardlinks and st.st_nlink > 1:
                    raise SandboxUnavailable(f"hardlink escape rejected inside sandbox root: {child}")
            elif stat.S_ISLNK(st.st_mode):
                _check_overlay_target(root_path, child, os.readlink(name, dir_fd=fd))

    try:
        st_before = os.fstat(root_fd)
        scan(root_fd, Path("."))
    except (OSError, OverlayCommitError, RecursionError) as exc:
        raise SandboxUnavailable("sandbox root traversal rejected") from exc
    finally:
        os.close(root_fd)

    # Re-verify root (st_dev, st_ino) to detect TOCTOU directory swap
    try:
        recheck_fd = _open_dir_nofollow(root_path)
    except OSError as exc:
        raise SandboxUnavailable(
            f"sandbox root disappeared or became symlink during verification: {root_path}: {exc}"
        ) from exc
    try:
        st_after = os.fstat(recheck_fd)
    finally:
        os.close(recheck_fd)

    if (st_before.st_dev, st_before.st_ino) != (st_after.st_dev, st_after.st_ino):
        raise SandboxUnavailable(
            f"sandbox root identity changed during pre-flight verification: "
            f"({st_before.st_dev}, {st_before.st_ino}) != ({st_after.st_dev}, {st_after.st_ino})"
        )

    return RootIdentity(
        path=root_path,
        st_dev=st_before.st_dev,
        st_ino=st_before.st_ino,
        checked_files=checked_files,
    )


def is_landlock_available(*, lsm_path: Path = Path("/sys/kernel/security/lsm")) -> bool:
    """Return True if the Linux kernel reports Landlock LSM support."""
    try:
        text = lsm_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    modules = {m.strip().lower() for m in text.split(",") if m.strip()}
    return "landlock" in modules


def build_linux_unshare_landlock_argv(
    argv: Sequence[str],
    *,
    root: str | os.PathLike[str],
    unshare_bin: str = "unshare",
    allow_network: bool = False,
) -> list[str]:
    """Build Linux `unshare` + Landlock-scoped command argv."""
    cmd = list(argv)
    if not cmd or any(not isinstance(a, str) or not a for a in cmd):
        raise ValueError("argv must be a non-empty sequence of non-empty strings")

    result = [
        unshare_bin,
        "--user",
        "--map-root-user",
        "--mount",
        "--pid",
        "--fork",
    ]
    if not allow_network:
        result.append("--net")
    result.extend(["--wd", str(root), "--"])
    result.extend(cmd)
    return result


def build_macos_sandbox_exec_argv(
    argv: Sequence[str],
    *,
    root: str | os.PathLike[str],
    sandbox_exec_bin: str = "sandbox-exec",
    allow_network: bool = False,
) -> list[str]:
    """Build macOS `sandbox-exec` Seatbelt command argv scoped to ``root``."""
    cmd = list(argv)
    if not cmd or any(not isinstance(a, str) or not a for a in cmd):
        raise ValueError("argv must be a non-empty sequence of non-empty strings")

    escaped_root = str(root).replace("\\", "\\\\").replace('"', '\\"')
    rules = [
        "(version 1)",
        "(deny default)",
        "(allow process*)",
        "(allow file-read* (subpath \"/usr\") (subpath \"/bin\") (subpath \"/System\") (subpath \"/Library\"))",
        f'(allow file-read* file-write* (subpath "{escaped_root}"))',
    ]
    if allow_network:
        rules.append("(allow network*)")
    profile = "\n".join(rules)
    return [sandbox_exec_bin, "-p", profile, "--", *cmd]


class ExecSandboxRunner:
    """Fail-closed command sandbox runner (`H08-S10-13`).

    - Verifies root with `O_NOFOLLOW`, `(st_dev, st_ino)`, and hardlink rejection (`st_nlink > 1`).
    - Builds isolated `bwrap` + seccomp commands on Linux or `sandbox-exec` on macOS.
    - Never silently downgrades to unsandboxed execution: raises :class:`SandboxUnavailable`.
    """

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        allow_network: bool = False,
        reject_hardlinks: bool = True,
        platform_name: str | None = None,
        which: Callable[[str], str | None] = shutil.which,
        landlock_available: bool | None = None,
        command_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self.root = Path(root)
        self.allow_network = bool(allow_network)
        self.reject_hardlinks = bool(reject_hardlinks)
        self.platform_name = sys.platform if platform_name is None else platform_name
        self._which = which
        # Keep the old keyword for callers; Linux now requires bwrap, not Landlock.
        self._command_runner = command_runner

    def _check_backend(self) -> tuple[str, str]:
        if self.platform_name.startswith("linux"):
            binary = self._which("bwrap")
            if not binary:
                raise SandboxUnavailable("Linux exec_sandbox unavailable: 'bwrap' binary not found")
            if self.allow_network:
                raise SandboxUnavailable("Linux exec_sandbox only supports isolated networking")
            return "linux", binary

        if self.platform_name == "darwin":
            sb_bin = self._which("sandbox-exec")
            if not sb_bin:
                raise SandboxUnavailable("macOS exec_sandbox unavailable: 'sandbox-exec' binary not found")
            return "darwin", sb_bin

        raise SandboxUnavailable(f"exec_sandbox unavailable on unsupported platform: {self.platform_name!r}")

    def preflight(self) -> RootIdentity:
        """Verify backend availability and root filesystem invariants (fail-closed)."""
        self._check_backend()
        return verify_sandbox_root(self.root, reject_hardlinks=self.reject_hardlinks)

    def build_argv(self, argv: Sequence[str], *, seccomp_fd: int | None = None) -> list[str]:
        """Run fail-closed pre-flight checks and return sandbox-wrapped argv."""
        backend, binary = self._check_backend()
        identity = verify_sandbox_root(self.root, reject_hardlinks=self.reject_hardlinks)
        if backend == "linux":
            return build_bwrap_argv(argv, BwrapConfig(
                workspace=identity.path, bwrap_bin=binary, isolated_root=True,
                mask_credentials=False, seccomp_fd=seccomp_fd,
                extra_credential_paths=tuple(identity.path.resolve() / name for name in DEFAULT_WORKSPACE_CREDENTIAL_FILES),
            ))
        return build_macos_sandbox_exec_argv(
            argv,
            root=identity.path,
            sandbox_exec_bin=binary,
            allow_network=self.allow_network,
        )

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: float | None = None,
        env: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Execute ``argv`` inside the fail-closed sandbox (never downgrades)."""
        with self.launch_spec(argv) as (wrapped, fds):
            return self._run(wrapped, timeout, env, pass_fds=fds)

    @contextmanager
    def launch_spec(self, argv: Sequence[str]) -> Iterator[tuple[list[str], tuple[int, ...]]]:
        """Hold the seccomp descriptor open until the launcher has spawned."""
        if self.platform_name.startswith("linux"):
            self._check_backend()
            with tempfile.TemporaryFile() as bpf:
                bpf.write(compile_seccomp_bpf().to_bytes())
                bpf.seek(0)
                yield self.build_argv(argv, seccomp_fd=bpf.fileno()), (bpf.fileno(),)
        else:
            yield self.build_argv(argv), ()

    def _run(self, wrapped: Sequence[str], timeout: float | None, env: Mapping[str, str] | None,
             *, pass_fds: tuple[int, ...] = ()) -> subprocess.CompletedProcess[str]:
        if self._command_runner is not None:
            kwargs = {"pass_fds": pass_fds} if pass_fds else {}
            return self._command_runner(wrapped, cwd=str(self.root), timeout=timeout, env=env, **kwargs)
        return subprocess.run(
            wrapped, cwd=str(self.root), env=None if env is None else dict(env),
            capture_output=True, text=True, timeout=timeout, check=False, pass_fds=pass_fds,
        )
