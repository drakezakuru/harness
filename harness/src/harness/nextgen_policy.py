"""Immutable owner policy and explicit fixture/worktree binding for NextGenSqX.

An owner grant is supplied by the trusted caller as an ``OwnerGrant`` object.  A
model response, a task's source text, or an ``approved`` flag inside repository
content is not a grant.  Fixture configuration may create only a clearly marked
deterministic fixture grant; it cannot name provider credentials, shell commands,
production paths, or a real service.

The CLI accepts ``--root`` only for a state previously bound by a trusted adapter
using ``prebind_root``.  ``--fixture-root`` must be a dedicated Git worktree with
an explicit fixture marker.  This prevents an invocation against a shared
checkout or someone else's worktree from becoming authorization.
"""

from __future__ import annotations

import dataclasses
import errno
import fcntl
import hashlib
import os
import re
import stat
import subprocess
import threading
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Mapping

from .nextgen_work import (
    SCHEMA_VERSION,
    WorkError,
    WorkIntent,
    OwnerGrant,
    canonical_json,
    digest_json,
    load_json_object,
    reject_budget_aliases,
    validate_paths,
)

FIXTURE_MARKER = ".nextgen-fixture-root.json"
FIXTURE_MODE = "deterministic-fixture-v1"
_FIXTURE_BRANCH = re.compile(r"impl/nextgen-fixture-[A-Za-z0-9][A-Za-z0-9_.-]{0,96}\Z")
_REVIEW_BRANCH = re.compile(r"impl/nextgen-[A-Za-z0-9][A-Za-z0-9_.-]{0,160}\Z")
_MAX_CONFIG_BYTES = 2_000_000
_PROTECTED_PREFIXES = (
    "dontdo/", ".github/", "deploy/", ".ssh/", ".config/",
)
_PROTECTED_EXACT = frozenset({
    "AGENTS.md", "backend/AGENTS.md", "harness/src/harness/nextgen_policy.py",
    "harness/src/harness/nextgen_supervisor.py", "harness/src/harness/nextgen_store.py",
    "harness/src/harness/cli.py", "harness/src/harness/cli_parser.py",
})
_SECRET_SUFFIXES = (".key", ".pem", ".p12", ".pfx", ".env", ".session", ".netrc")


class PolicyError(WorkError):
    """Authority or root-binding failure."""


@dataclass(frozen=True)
class RootBinding:
    """Pinned canonical root identity, branch, owner program, and base commit."""

    program_id: str
    root: str
    branch: str
    base_sha: str
    root_device: int
    root_inode: int
    marker_sha256: str
    fixture: bool

    def __post_init__(self) -> None:
        if not self.program_id or not isinstance(self.program_id, str):
            raise PolicyError("root.program")
        path = Path(self.root)
        if not path.is_absolute() or str(path) != str(path.resolve(strict=False)) or str(path) == "/":
            raise PolicyError("root:not_canonical")
        if not isinstance(self.base_sha, str) or re.fullmatch(r"[0-9a-f]{40}", self.base_sha) is None:
            raise PolicyError("root.base")
        if type(self.root_device) is not int or type(self.root_inode) is not int:
            raise PolicyError("root.identity")
        if (self.root_device < 0 or self.root_inode <= 0 or
                not isinstance(self.marker_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", self.marker_sha256) is None):
            raise PolicyError("root.marker")
        if not isinstance(self.branch, str) or not _REVIEW_BRANCH.fullmatch(self.branch):
            raise PolicyError("root.branch")
        if self.fixture and not _FIXTURE_BRANCH.fullmatch(self.branch):
            raise PolicyError("root.fixture_branch")
        if type(self.fixture) is not bool:
            raise PolicyError("root.flags")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RootBinding":
        expected = set(cls.__dataclass_fields__)
        if not isinstance(data, Mapping) or set(data) != expected:
            raise PolicyError("root.record")
        return cls(**data)

    @property
    def path(self) -> Path:
        return Path(self.root)

    def verify(self) -> None:
        """Revalidate filesystem, marker and Git identity at an execution edge."""

        try:
            info = os.lstat(self.root)
        except OSError as exc:
            raise PolicyError("root:missing") from exc
        if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != (self.root_device, self.root_inode):
            raise PolicyError("root:identity_changed")
        if info.st_uid != os.getuid():
            raise PolicyError("root:owner")
        expected = _git(self.path, "symbolic-ref", "--quiet", "--short", "HEAD")
        if expected != self.branch:
            raise PolicyError("root:branch_changed")
        marker_name = FIXTURE_MARKER if self.fixture else ".nextgen-prebound-root.json"
        marker = safe_rooted_path(self, marker_name, allow_missing=False,
                                  allow_hardlinked_read=True, must_exist=True)
        if hashlib.sha256(marker.read_bytes()).hexdigest() != self.marker_sha256:
            raise PolicyError("root:marker_changed")


def _safe_read(path: Path) -> bytes:
    try:
        info = path.lstat()
    except OSError as exc:
        raise PolicyError("config:missing_or_unreadable") from exc
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise PolicyError("config:not_regular_file")
    if info.st_size > _MAX_CONFIG_BYTES:
        raise PolicyError("config:size")
    with path.open("rb") as stream:
        current = os.fstat(stream.fileno())
        if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
            raise PolicyError("config:changed_during_read")
        if current.st_nlink != 1 or current.st_uid != os.getuid():
            raise PolicyError("config:owner_or_hardlink")
        data = stream.read(_MAX_CONFIG_BYTES + 1)
    if len(data) > _MAX_CONFIG_BYTES:
        raise PolicyError("config:size")
    return data


def _git(root: Path, *args: str, environ: Mapping[str, str] | None = None) -> str:
    """Bounded, no-prompt Git inspection with neutral global configuration."""

    env = {"PATH": "/usr/bin:/bin", "HOME": os.devnull, "LC_ALL": "C",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0"}
    if environ is not None and isinstance(environ.get("PATH"), str):
        env["PATH"] = environ["PATH"]
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "-c", "core.hooksPath=" + os.devnull, *args],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=10, check=False, env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PolicyError("root:git_inspection") from exc
    if result.returncode != 0:
        raise PolicyError("root:git_inspection")
    try:
        return result.stdout.decode("ascii").strip()
    except UnicodeDecodeError as exc:
        raise PolicyError("root:git_output") from exc


def inspect_git_root(root: str | Path, *, environ: Mapping[str, str] | None = None) -> tuple[Path, str, str]:
    """Return canonical Git root/branch/HEAD; detached/foreign roots are refused."""

    raw = Path(root)
    if os.fspath(root) != str(raw) or not raw.is_absolute() or Path(root).resolve(strict=False) != raw:
        raise PolicyError("root:must_be_canonical")
    info = raw.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or info.st_uid != os.getuid():
        raise PolicyError("root:owner_or_type")
    canonical = Path(_git(raw, "rev-parse", "--show-toplevel", environ=environ))
    if canonical != raw:
        raise PolicyError("root:not_worktree_root")
    branch = _git(raw, "symbolic-ref", "--quiet", "--short", "HEAD", environ=environ)
    head = _git(raw, "rev-parse", "--verify", "HEAD^{commit}", environ=environ)
    return raw, branch, head


def _require_common_marker_fields(marker: Mapping[str, Any], *, root: Path, program_id: str) -> None:
    if marker.get("schema_version") != SCHEMA_VERSION or marker.get("root") != str(root):
        raise PolicyError("marker:binding")
    if marker.get("program_id") != program_id:
        raise PolicyError("marker:program")


def _binding_from_marker(root: Path, marker: Mapping[str, Any], *, fixture: bool,
                         environ: Mapping[str, str] | None = None) -> RootBinding:
    expected = {"schema_version", "program_id", "root", "fixture"}
    if set(marker) != expected or marker.get("fixture") is not fixture:
        raise PolicyError("marker:record")
    root, branch, head = inspect_git_root(root, environ=environ)
    _require_common_marker_fields(marker, root=root, program_id=str(marker.get("program_id")))
    marker_path = root / (FIXTURE_MARKER if fixture else ".nextgen-prebound-root.json")
    if not _FIXTURE_BRANCH.fullmatch(branch) if fixture else not _REVIEW_BRANCH.fullmatch(branch):
        raise PolicyError("root:branch_not_dedicated")
    info = root.lstat()
    return RootBinding(
        program_id=marker["program_id"], root=str(root), branch=branch, base_sha=head,
        root_device=info.st_dev, root_inode=info.st_ino,
        marker_sha256=hashlib.sha256(_safe_read(marker_path)).hexdigest(), fixture=fixture,
    )


def bind_fixture_root(root: str | Path, *, marker_text: str | bytes | None = None,
                      environ: Mapping[str, str] | None = None) -> RootBinding:
    """Inspect a dedicated fixture; this binds a root but grants no real autonomy."""

    root_path = Path(root)
    marker_path = root_path / FIXTURE_MARKER
    raw = marker_text if marker_text is not None else _safe_read(marker_path)
    marker = load_json_object(raw)
    return _binding_from_marker(root_path, marker, fixture=True, environ=environ)


def prebind_root(root: str | Path, *, program_id: str, branch: str,
                 marker_text: str | bytes | None = None,
                 environ: Mapping[str, str] | None = None) -> RootBinding:
    """Trusted adapter boundary: bind only an explicitly owner-prepared worktree.

    There is no public CLI command for this operation.  The adapter must supply
    the out-of-band ``program_id``/branch and a separately written private root
    marker.  Repository content itself does not create an owner grant.
    """

    root_path = Path(root)
    marker_path = root_path / ".nextgen-prebound-root.json"
    marker = load_json_object(marker_text if marker_text is not None else _safe_read(marker_path))
    if marker.get("program_id") != program_id:
        raise PolicyError("marker:program")
    _canonical, actual_branch, _head = inspect_git_root(root_path, environ=environ)
    if branch != actual_branch:
        raise PolicyError("marker:branch")
    return _binding_from_marker(root_path, marker, fixture=False, environ=environ)


def safe_rooted_path(binding: RootBinding, rel_path: str, *, allow_missing: bool = True,
                     allow_hardlinked_read: bool = False, must_exist: bool = False) -> Path:
    """Resolve one relative file without symlink/traversal/hardlink escapes.

    Existing components must be real directories/files.  A missing final file is
    returned only when its existing parent is safe.  Callers must revalidate at
    each use rather than cache a writable path after a root change.
    """

    validate_paths((rel_path,))
    current = binding.path
    parts = rel_path.split("/")
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            if allow_missing and not must_exist and index >= 1:
                return current
            raise PolicyError("path:missing") from None
        except OSError as exc:
            raise PolicyError("path:inspection") from exc
        if stat.S_ISLNK(info.st_mode) or info.st_uid != os.getuid():
            raise PolicyError("path:symlink_or_owner")
        if info.st_nlink > 1 and not stat.S_ISDIR(info.st_mode) and not (allow_hardlinked_read and stat.S_ISREG(info.st_mode)):
            raise PolicyError("path:hardlink")
        if index < len(parts) - 1:
            if not stat.S_ISDIR(info.st_mode):
                raise PolicyError("path:parent_not_directory")
        elif not (stat.S_ISREG(info.st_mode) or (allow_missing and stat.S_ISDIR(info.st_mode))):
            raise PolicyError("path:not_regular")
    resolved = current.resolve(strict=False)
    if resolved != binding.path and binding.path not in resolved.parents:
        raise PolicyError("path:escape")
    return current


def _path_matches(pattern: str, path: str) -> bool:
    if pattern == path:
        return True
    if pattern.endswith("/**"):
        return path.startswith(pattern[:-3] + "/")
    pure = PurePosixPath(path)
    # PurePath.match is segment-aware; reject a pattern that could match a dotfile
    # implicitly so owners see exactly what they accepted.
    if any(part.startswith(".") and not part.startswith(pattern.split("/")[0]) for part in pure.parts):
        return False
    return pure.match(pattern)


def _protected(path: str) -> bool:
    normalized = path.casefold()
    basename = path.rsplit("/", 1)[-1].casefold()
    if any(normalized.startswith(prefix.casefold()) for prefix in _PROTECTED_PREFIXES):
        return True
    if normalized in {item.casefold() for item in _PROTECTED_EXACT}:
        return True
    return basename.startswith((".env", "id_rsa", "id_ed25519")) or normalized.endswith(_SECRET_SUFFIXES)


class PinnedStateDirectory:
    """Private descriptor-relative SQLite access with checked replacement boundaries.

    The main database descriptor anchors its inode. WAL/SHM/journal are checked
    before SQLite opens them and again after use: SQLite may legitimately remove
    idle sidecars, so a permanently pinned sidecar inode would be incorrect.
    """
    _SIDECARS = ("state.sqlite3-wal", "state.sqlite3-shm", "state.sqlite3-journal")

    def __init__(self, path, *, readonly=False):
        if type(readonly) is not bool:
            raise TypeError("state:readonly_requires_bool")
        self._readonly = readonly
        raw = os.fspath(path)
        self.path = Path(os.path.abspath(raw))
        if (not isinstance(raw, str) or not Path(raw).is_absolute() or ".." in self.path.parts
                or os.path.realpath(raw) != os.fspath(self.path)):
            raise PolicyError("state:absolute_canonical_path_required")
        self._closed = False
        self._close_lock = threading.RLock()
        self._nodes = []
        initial_fd = None
        database_fd = None
        try:
            initial_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0))
            fd = initial_fd
            relative = ""
            for part in self.path.parts[1:]:
                if part in ("", ".", ".."):
                    raise PolicyError("state:unsafe_component")
                relative = relative + "/" + part
                next_fd = self._open_directory(part, fd, part == self.path.name, readonly=self._readonly)
                # Only the temporary filesystem root is retired here. Every
                # validated ancestor remains owned by _nodes until close.
                self._nodes.append((relative, next_fd))
                fd = next_fd
                if initial_fd is not None:
                    try:
                        self._release_unpublished_descriptor(initial_fd)
                    except BaseException as failure:
                        self._discard_unpublished((initial_fd,), failure)
                        raise
                    initial_fd = None
            if not self._nodes:
                raise PolicyError("state:root_cannot_be_filesystem_root")
            self._fd = fd
            flags = os.O_RDONLY if self._readonly else os.O_RDWR
            flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            try:
                database_fd = os.open("state.sqlite3", flags, dir_fd=self._fd)
            except FileNotFoundError:
                if self._readonly:
                    raise PolicyError("state:database_missing") from None
                try:
                    database_fd = os.open("state.sqlite3", flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=self._fd)
                except FileExistsError:
                    # A genuine competing creator supplied an unverified file.
                    # Do not adopt it as a successful O_EXCL construction.
                    raise PolicyError("state:private_path") from None
            self._database = database_fd
            self._check_file(database_fd, "state.sqlite3", "state.sqlite3")
            self._check_sidecars(self._fd)
        except BaseException as failure:
            # Includes the database opened before a subsequent identity check
            # fails; a logically unpublished root must own no live descriptors.
            self._discard_unpublished(
                (initial_fd, database_fd, *(fd for _, fd in self._nodes)), failure)
            raise

    @staticmethod
    def _release_unpublished_descriptor(descriptor):
        """Best-effort close before publication, proving ambiguous release.

        Probe fstat and fcntl after any close error. If either still sees this
        exact fd, retry its real close once; otherwise consider it released.
        The original constructor failure remains the outward exception.
        """
        try:
            os.close(descriptor)
        except OSError as exc:
            for inspect in (os.fstat, lambda value: fcntl.fcntl(value, fcntl.F_GETFD)):
                try:
                    inspect(descriptor)
                except OSError as inspection:
                    if inspection.errno == errno.EBADF:
                        return True
                else:
                    # A close wrapper may report EBADF before doing the real
                    # close. Probe ownership, then retry this exact live fd.
                    break
            os.close(descriptor)
            return True
        return True

    @classmethod
    def _discard_unpublished(cls, descriptors, failure):
        """Best-effort rollback which never replaces the constructor failure.

        Each unpublished fd remains owned until its release is established.
        Ambiguity is visible as an exception note, never as successful
        construction or a fabricated EBADF. Formatting must not mask failure.
        """
        for descriptor in descriptors:
            if descriptor is None:
                continue
            try:
                cls._release_unpublished_descriptor(descriptor)
            except BaseException as cleanup_failure:
                try:
                    failure.add_note(
                        f"unpublished descriptor cleanup incomplete: {cleanup_failure!r}")
                except BaseException:
                    pass

    @staticmethod
    def _open_directory(name, dir_fd, is_state, *, readonly=False):
        flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(name, flags, dir_fd=dir_fd)
        except FileNotFoundError:
            if not is_state:
                raise PolicyError("state:parent_missing") from None
            if readonly:
                raise PolicyError("state:missing") from None
            try:
                os.mkdir(name, 0o700, dir_fd=dir_fd)
            except FileExistsError:
                # The open below must still prove directory and inode identity;
                # a racing symlink or file is never accepted as a substitute.
                pass
            fd = os.open(name, flags, dir_fd=dir_fd)
        try:
            info = os.fstat(fd)
            owner = info.st_uid
            if not stat.S_ISDIR(info.st_mode) or info.st_nlink < 2 or owner not in (0, os.getuid()):
                raise PolicyError("state:unsafe_directory")
            mode = stat.S_IMODE(info.st_mode)
            # Trusted OS roots / and /tmp differ from private program state. All
            # writable private ancestors must belong to this user and be non-shared.
            shared = bool(mode & 0o022)
            if shared and not (owner == 0 and info.st_mode & stat.S_ISVTX):
                raise PolicyError("state:shared_directory")
            if is_state and (owner != os.getuid() or mode != 0o700):
                raise PolicyError("state:private_directory_required")
        except BaseException as failure:
            # This exact descriptor belongs to _open_directory until it returns.
            PinnedStateDirectory._discard_unpublished((fd,), failure)
            raise
        return fd

    def _verify_directory(self):
        if self._closed:
            raise PolicyError("state:closed")
        if self._database is None:
            raise PolicyError("state:close_incomplete")
        for index, (relative, fd) in enumerate(self._nodes):
            parent = self._nodes[index - 1][1] if index else os.open("/", os.O_RDONLY | os.O_DIRECTORY)
            try:
                current = os.stat(relative.rsplit("/", 1)[-1], dir_fd=parent, follow_symlinks=False)
                info = os.fstat(fd)
                is_state = index == len(self._nodes) - 1
                if (not os.path.samestat(current, info) or not stat.S_ISDIR(info.st_mode)
                        or info.st_uid not in (0, os.getuid())):
                    raise PolicyError("state:path_replaced")
                shared = bool(stat.S_IMODE(info.st_mode) & 0o022)
                if shared and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX):
                    raise PolicyError("state:shared_directory")
                if is_state and stat.S_IMODE(info.st_mode) != 0o700:
                    raise PolicyError("state:private_directory_required")
            finally:
                if index == 0:
                    os.close(parent)
        current = os.lstat(self.path)
        if not os.path.samestat(current, os.fstat(self._fd)):
            raise PolicyError("state:root_replaced")

    def _check_file(self, fd, name, basename, *, allow_unlinked_sidecar=False):
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() \
                or info.st_nlink > 1:
            raise PolicyError("state:unsafe_file_identity")
        if info.st_nlink == 0:
            # A valid SQLite commit may unlink a rollback journal while another
            # pinned-root reader holds this same regular, private descriptor.
            # Only explicitly validated sidecars may disappear in that window.
            # A still-existing name must match below; never reopen its target.
            if not allow_unlinked_sidecar:
                raise PolicyError("state:unsafe_file_identity")
            if info.st_mode & 0o077:
                raise PolicyError("state:private_file_required")
            try:
                current = os.stat(basename, dir_fd=self._fd, follow_symlinks=False)
            except FileNotFoundError:
                return info
        else:
            current = os.stat(basename, dir_fd=self._fd, follow_symlinks=False)
        if info.st_mode & 0o077 or current.st_mode & 0o077:
            raise PolicyError("state:private_file_required")
        if not os.path.samestat(info, current):
            raise PolicyError("state:file_replaced")
        return info

    def _check_sidecars(self, dir_fd):
        for name in self._SIDECARS:
            fd = None
            try:
                fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=dir_fd)
            except FileNotFoundError:
                continue
            try:
                self._check_file(fd, name, name, allow_unlinked_sidecar=True)
            finally:
                os.close(fd)

    def stat(self, name):
        if name != "state.sqlite3":
            raise PolicyError("state:unexpected_path")
        self._verify_directory()
        return self._check_file(self._database, name, name)

    def connect(self):
        import sqlite3
        self._verify_directory()
        self._check_sidecars(self._fd)
        conn = None
        try:
            mode = "ro" if self._readonly else "rw"
            uri = "file:/proc/self/fd/" + str(self._fd) + "/state.sqlite3?mode=" + mode
            conn = sqlite3.connect(uri, uri=True, timeout=5.0, isolation_level=None)
            self.verify_database(conn)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA trusted_schema=OFF")
            if self._readonly:
                # Session-local read settings remain enforced, but no database,
                # journal, schema or durability mutation is made for inspection.
                conn.execute("PRAGMA query_only=ON")
            else:
                # WAL indexes are memory-mapped and cannot safely be continually
                # removed/recreated by short-lived pollers while a supervisor starts.
                # FULL synchronous rollback journaling is durable without an mmap
                # race; each commit remains crash-atomic across independent CLIs.
                conn.execute("PRAGMA journal_mode=DELETE")
                conn.execute("PRAGMA synchronous=FULL")
            self.verify_database(conn)
            return conn
        except BaseException:
            if conn is not None:
                conn.close()
            raise

    def verify_database(self, conn):
        self._check_sidecars(self._fd)
        try:
            filename = conn.execute("PRAGMA database_list").fetchone()[2]
            opened = os.stat(filename)
        except (sqlite3.Error, OSError, IndexError, TypeError) as exc:
            raise PolicyError("state:database_identity") from exc
        self._verify_directory()
        pinned = self.stat("state.sqlite3")
        if not os.path.samestat(pinned, opened):
            raise PolicyError("state:database_replaced")

    def close_connection(self, conn):
        # Always close the SQLite handle, but revalidate both before and after
        # close-time WAL checkpointing and sidecar removal/recreation.
        try:
            self.verify_database(conn)
        finally:
            conn.close()
        self.stat("state.sqlite3")
        self._check_sidecars(self._fd)

    @staticmethod
    def _close_owned_descriptor(descriptor):
        """Return a reported error only after proving its fd was released.

        A close wrapper may report EBADF after already completing the real
        close. Never swallow that report: the caller preserves the first
        failure while reclaiming only descriptors observed closed, then its
        empty retry commits the requested close. Unexpected/live failures
        still own the fd and must not be converted into success.
        """
        try:
            os.close(descriptor)
        except OSError as exc:
            for inspect in (os.fstat,
                            lambda value: fcntl.fcntl(value, fcntl.F_GETFD)):
                try:
                    inspect(descriptor)
                except OSError as inspection:
                    if inspection.errno == errno.EBADF:
                        return exc
                else:
                    break
            # Keep a live fd and its reported close error for ordinary retry.
            raise
        return None

    def close(self):
        with self._close_lock:
            if self._closed:
                return
            # Partial progress is committed to owned bookkeeping, not the final
            # closed flag. Only normal syscall success or a measured absent fd can
            # relinquish a descriptor. Preserve the first reported error even when
            # other remaining descriptors can be safely drained in this call.
            pending = None
            if self._database is not None:
                error = self._close_owned_descriptor(self._database)
                if pending is None:
                    pending = error
                self._database = None
            while self._nodes:
                _relative, fd = self._nodes[0]
                error = self._close_owned_descriptor(fd)
                if pending is None:
                    pending = error
                del self._nodes[0]
            if pending is not None:
                # A second ordinary call sees no known-released descriptors and
                # commits the closed state without repeating a stale raw fd.
                raise pending
            self._closed = True


class NextGenPolicy:
    """Immutable action/path/tool allowlists and bounded candidate backpressure."""

    def __init__(self, grant: OwnerGrant, *, max_pending_candidates: int = 2) -> None:
        if not isinstance(grant, OwnerGrant):
            raise PolicyError("policy:owner_grant_required")
        if type(max_pending_candidates) is not int or not 1 <= max_pending_candidates <= 64:
            raise PolicyError("policy:backpressure")
        self.grant = grant
        self.max_pending_candidates = max_pending_candidates

    @property
    def digest(self) -> str:
        return self.grant.digest

    def to_dict(self) -> dict[str, Any]:
        return {"grant": self.grant.to_dict(), "max_pending_candidates": self.max_pending_candidates}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "NextGenPolicy":
        if not isinstance(data, Mapping) or set(data) != {"grant", "max_pending_candidates"}:
            raise PolicyError("policy:record")
        return cls(OwnerGrant.from_dict(data["grant"]), max_pending_candidates=data["max_pending_candidates"])

    def validate_intent(self, intent: WorkIntent) -> None:
        if not isinstance(intent, WorkIntent) or intent.accepted_intent is not True:
            raise PolicyError("intent:owner_acceptance_required")
        if intent.grant != self.grant:
            raise PolicyError("intent:authority_epoch")
        if intent.fixture and not intent.owner_id.startswith("human:"):
            raise PolicyError("fixture:task_owner")
        if intent.selected_action not in self.grant.actions:
            raise PolicyError("intent:action_not_granted")
        if not intent.tools or any(tool not in self.grant.tools for tool in intent.tools):
            raise PolicyError("intent:tool_not_granted")
        for path in (*intent.owned_paths, *intent.evidence_paths):
            if _protected(path):
                raise PolicyError("intent:protected_path")
            if not any(_path_matches(pattern, path) for pattern in self.grant.owned_paths):
                raise PolicyError("intent:path_not_granted")

    def admits_candidate(self, pending_candidates: int) -> bool:
        if type(pending_candidates) is not int or pending_candidates < 0:
            raise PolicyError("backpressure:count")
        return pending_candidates < self.max_pending_candidates


@dataclass(frozen=True)
class FixtureConfig:
    """Validated deterministic fixture; never a provider or real-agent config."""

    binding: RootBinding
    policy: NextGenPolicy
    tasks: tuple[WorkIntent, ...]
    config_digest: str
    # Old positional callers retain deterministic-fixture-v1. Composition is a
    # separate explicit choice, never inferred from a root or a task path.
    fixture_mode: str = FIXTURE_MODE

    def __post_init__(self) -> None:
        if self.fixture_mode not in {FIXTURE_MODE, "deterministic-composition-v1"}:
            raise PolicyError("fixture:mode")

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.fixture_mode,
            "fixture": True,
            "config_digest": self.config_digest,
            "binding": self.binding.to_dict(),
            "grant": self.policy.grant.to_dict(),
            "tasks": [task.to_dict() for task in self.tasks],
        }


def load_fixture_config(config_path: str | Path, binding: RootBinding) -> FixtureConfig:
    """Load the deterministic schema; composition may pin private external intake.

    Legacy fixture intake remains root-confined. A detached candidate's config
    contains its parent SHA and therefore cannot be committed inside that same
    parent without creating a fixed-point or a dirty source. Explicit
    composition alone may use a canonical owner-owned file outside the root.
    """

    if not binding.fixture:
        raise PolicyError("fixture:binding_required")
    config = Path(config_path)
    if not config.is_absolute() or config.resolve(strict=False) != config:
        raise PolicyError("fixture:config_outside_root")
    raw = load_json_object(_safe_read(config))
    inside = binding.path in config.parents
    if not inside and raw.get("mode") != "deterministic-composition-v1":
        raise PolicyError("fixture:config_outside_root")
    if inside:
        config_binding = dataclasses.replace(binding, fixture=False)
        safe_rooted_path(config_binding, str(config.relative_to(binding.path)).replace(os.sep, "/"),
                         allow_hardlinked_read=True, must_exist=True)
    reject_budget_aliases(raw)
    expected = {"schema_version", "mode", "fixture", "program_id", "grant", "tasks"}
    if set(raw) != expected or raw["schema_version"] != SCHEMA_VERSION:
        raise PolicyError("fixture:schema")
    if raw["mode"] not in {FIXTURE_MODE, "deterministic-composition-v1"} \
            or raw["fixture"] is not True or raw["program_id"] != binding.program_id:
        raise PolicyError("fixture:mode")
    grant = OwnerGrant.from_dict(raw["grant"])
    if grant.program_id != binding.program_id or grant.decision_ref != "fixture:out-of-band-owner-approval":
        raise PolicyError("fixture:grant")
    # Only the fixture's deterministic effects/test channels can be granted here.
    if set(grant.actions) != {"fixture.process"} or set(grant.tools) != {"deterministic-fixture"}:
        raise PolicyError("fixture:tool_grant")
    if any(isinstance(value, str) and any(word in value.casefold()
           for word in ("provider_key", "api_key", "credential", "password"))
           for value in raw["grant"].values()):
        raise PolicyError("fixture:credentials")
    tasks: list[WorkIntent] = []
    for item in raw["tasks"]:
        if not isinstance(item, dict) or item.get("fixture") is not True:
            raise PolicyError("fixture:task_mode")
        intent = WorkIntent.from_dict(item)
        if (intent.program_id != binding.program_id or intent.branch != binding.branch
                or intent.worktree != "." or intent.parent_base_sha != binding.base_sha):
            raise PolicyError("fixture:task_binding")
        tasks.append(intent)
    if len({task.stable_task_key for task in tasks}) != len(tasks):
        raise PolicyError("fixture:stable_task_key")
    policy = NextGenPolicy(grant, max_pending_candidates=1)
    for intent in tasks:
        policy.validate_intent(intent)
    return FixtureConfig(binding, policy, tuple(tasks), digest_json(raw), raw["mode"])


__all__ = [
    "FIXTURE_MARKER", "FIXTURE_MODE", "FixtureConfig", "NextGenPolicy", "PolicyError", "RootBinding",
    "bind_fixture_root", "inspect_git_root", "load_fixture_config", "prebind_root", "safe_rooted_path",
]
