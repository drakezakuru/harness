"""Verified SSH/rsync workspace sync transport over offline_upload_preview.

Implements:
- Pinned known_hosts verification against ServerProfile.fingerprint (no StrictHostKeyChecking=no).
- Array-only subprocess execution (never shell=True).
- dry_run_preview: executes rsync --dry-run --itemize-changes and parses itemized output.
- upload_staging: uploads candidate files into <workspace>/staging/<staging_id>/, computes
  the SHA-256 manifest + file digest revision (workspace_revision), and writes a local receipt.
- download_staging: downloads server staging/workspace files into local .harness-staging/<staging_id>/
  (which is a dotfile directory and therefore automatically excluded from uploads).
- compute_local_diff: computes unified diffs and file states (added, modified, unchanged,
  conflict, local_only) between local workspace, downloaded staging, and optional baseline.
- apply_local_diff: safely applies downloaded files to the local workspace while preserving
  both copies (<name>.conflict-<staging_id>) whenever a file has a local/remote conflict.
"""

from __future__ import annotations

import base64
import ctypes
import difflib
import errno
import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from uuid import UUID

from harness.config import Config
from harness.owner_client import RunResult
from harness.profile import (
    ProfileError,
    ServerProfile,
    host_address,
    host_fingerprint,
    label,
)
from harness.sync_preview import (
    EXCLUDES,
    OfflinePreview,
    PreviewError,
    _root,
    offline_upload_preview,
)
from harness.workspace_manifest import (
    LEGACY_MANIFEST_FORMAT,
    MANIFEST_FORMAT,
    ManifestEntry,
    ManifestError,
    manifest_digest,
    parse_entries,
    register_payload,
)

Runner = Callable[..., subprocess.CompletedProcess[str]]
KeyResolver = Callable[[str], str | os.PathLike[str]]

_STAGING_DIR_NAME = ".harness-staging"
_SAFE_REL_PART = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_. -]{0,254}$")


class TransportError(RuntimeError):
    """Fail-closed transport error; never echoes secret contents or raw keys."""


@dataclass(frozen=True)
class ItemizedChange:
    code: str
    path: str
    kind: str  # "add" | "update" | "meta"


@dataclass(frozen=True)
class DryRunPreviewResult:
    preview: OfflinePreview
    staging_id: str
    changes: tuple[ItemizedChange, ...]
    added: tuple[str, ...]
    updated: tuple[str, ...]
    raw_lines: tuple[str, ...]


@dataclass(frozen=True)
class WorkspaceRevision:
    revision: str
    server_id: str
    owner_id: str
    staging_id: str
    manifest_sha256: str
    files_count: int
    total_bytes: int
    destination: str
    created_at: float
    file_hashes: Mapping[str, str] = field(default_factory=dict)
    # Local-only receipt. `manifest_format` marks which digest algorithm produced
    # `manifest_sha256`; receipts written before manifest-v1 carry the legacy
    # marker. Neither kind is a server registry reference or proof of presence.
    manifest_format: str = MANIFEST_FORMAT
    result_hashes: Mapping[str, str] | None = None

    @property
    def is_registry_ref(self) -> bool:
        return False

    def to_dict(self) -> dict[str, Any]:
        data = {
            "manifest_format": self.manifest_format,
            "revision": self.revision,
            "server_id": self.server_id,
            "owner_id": self.owner_id,
            "staging_id": self.staging_id,
            "manifest_sha256": self.manifest_sha256,
            "files_count": self.files_count,
            "total_bytes": self.total_bytes,
            "destination": self.destination,
            "created_at": self.created_at,
            "file_hashes": dict(self.file_hashes),
        }
        if self.result_hashes is not None:
            data["result_hashes"] = dict(self.result_hashes)
        return data


@dataclass(frozen=True)
class DownloadResult:
    staging_id: str
    local_staging_dir: str
    source: str
    files: tuple[str, ...]
    file_hashes: Mapping[str, str]


@dataclass(frozen=True)
class FileDiffEntry:
    path: str
    status: str  # "added" | "modified" | "deleted" | "conflict" | "unchanged" | "local_only"
    local_sha256: str | None
    remote_sha256: str | None
    base_sha256: str | None
    unified_diff: str
    local_mode: int | None = None
    remote_mode: int | None = None


@dataclass(frozen=True)
class DiffReport:
    staging_id: str
    workspace_root: str
    staging_dir: str
    entries: tuple[FileDiffEntry, ...]
    # In-memory binding; the public CLI JSON schema does not change.
    baseline_receipt_sha256: str | None = None

    @property
    def added(self) -> tuple[str, ...]:
        return tuple(e.path for e in self.entries if e.status == "added")

    @property
    def modified(self) -> tuple[str, ...]:
        return tuple(e.path for e in self.entries if e.status == "modified")

    @property
    def conflicts(self) -> tuple[str, ...]:
        return tuple(e.path for e in self.entries if e.status == "conflict")

    @property
    def unchanged(self) -> tuple[str, ...]:
        return tuple(e.path for e in self.entries if e.status == "unchanged")

    @property
    def local_only(self) -> tuple[str, ...]:
        # Keep the legacy remote-absent view; use `deleted` for actionable deletions.
        return tuple(e.path for e in self.entries if e.status in {"local_only", "deleted"})

    @property
    def deleted(self) -> tuple[str, ...]:
        return tuple(e.path for e in self.entries if e.status == "deleted")

    def to_dict(self) -> dict[str, Any]:
        return {
            "staging_id": self.staging_id,
            "workspace_root": self.workspace_root,
            "staging_dir": self.staging_dir,
            "added": list(self.added),
            "modified": list(self.modified),
            "conflicts": list(self.conflicts),
            "unchanged": list(self.unchanged),
            "local_only": list(self.local_only),
            "deleted": list(self.deleted),
            "entries": [
                {
                    "path": e.path,
                    "status": e.status,
                    "local_sha256": e.local_sha256,
                    "remote_sha256": e.remote_sha256,
                    "base_sha256": e.base_sha256,
                    "unified_diff": e.unified_diff,
                    "local_mode": e.local_mode,
                    "remote_mode": e.remote_mode,
                }
                for e in self.entries
            ],
        }


@dataclass(frozen=True)
class ApplyResult:
    staging_id: str
    applied: tuple[str, ...]
    conflict_copies: tuple[str, ...]
    skipped: tuple[str, ...]
    rollback_id: str | None = None
    conflicts: tuple[str, ...] = ()
    status: str = "complete"  # "complete" | "partial" | "rolled_back"
    errors: tuple[str, ...] = ()


def fingerprint_from_known_hosts_line(line: str) -> str | None:
    """Compute OpenSSH SHA256:<base64> fingerprint from a single known_hosts line."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    fields = stripped.split()
    if len(fields) < 3:
        return None
    # Handle optional @cert-authority / @revoked markers
    key_b64 = fields[3] if fields[0].startswith("@") and len(fields) >= 4 else fields[2]
    try:
        blob = base64.b64decode(key_b64, validate=True)
    except (ValueError, TypeError):
        return None
    if not blob:
        return None
    digest = base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")
    return f"SHA256:{digest}"


def select_pinned_known_hosts(lines: Sequence[str], expected_fingerprint: str) -> list[str]:
    """Filter known_hosts lines matching the exact pinned SHA256 fingerprint."""
    try:
        wanted = host_fingerprint(expected_fingerprint)
    except ProfileError as exc:
        raise TransportError(f"invalid expected fingerprint: {exc}") from exc
    matched = [
        line.strip()
        for line in lines
        if isinstance(line, str) and fingerprint_from_known_hosts_line(line) == wanted
    ]
    if not matched:
        raise TransportError("host key fingerprint mismatch or missing in known_hosts")
    return matched


def verify_ssh_key_file(path: str | os.PathLike[str]) -> Path:
    """Validate local SSH private key file permissions (must be 0600, regular file, no symlink)."""
    p = Path(path)
    try:
        info = p.lstat()
    except OSError:
        raise TransportError("ssh key file is unavailable") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise TransportError("ssh key file must be a regular file (not a symlink)")
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o077:
        raise TransportError(f"ssh key file permissions {oct(mode)} are too open; required 0600")
    return p


def build_ssh_argv(
    profile: ServerProfile,
    *,
    key_file: Path,
    known_hosts_file: Path,
    connect_timeout: int = 10,
) -> tuple[str, ...]:
    """Build strict SSH command array with pinned UserKnownHostsFile and no agent/config fallback."""
    return (
        "ssh",
        "-F",
        "/dev/null",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "IdentityAgent=none",
        "-o",
        f"UserKnownHostsFile={known_hosts_file}",
        "-o",
        "GlobalKnownHostsFile=/dev/null",
        "-o",
        f"ConnectTimeout={int(connect_timeout)}",
        "-i",
        str(key_file),
        "-p",
        str(profile.port),
    )


def _format_rsh(ssh_argv: Sequence[str]) -> str:
    return " ".join(shlex.quote(part) for part in ssh_argv)


def build_rsync_upload_argv(
    preview: OfflinePreview,
    ssh_argv: Sequence[str],
    *,
    dry_run: bool,
    mirror: bool = False,
) -> tuple[str, ...]:
    """Build safe rsync argv array for dry-run preview or staging upload.

    There is no ``--ignore-existing``: a file already at the destination is compared by content
    (``--checksum``, permissions included) and replaced, so a stale or partially copied file is never taken
    for a finished one. ``mirror`` is for a private snapshot directory that holds exactly the transfer set:
    no ``--files-from`` and ``--delete``, which removes leftovers (including rsync temporaries of an
    interrupted run) from this upload's own server staging, never from any other directory.
    """
    flags = [
        "rsync",
        *(["--dry-run"] if dry_run else []),
        "--itemize-changes",
        "--recursive",
        "--checksum",
        "--perms",
        "--chmod=D755",
        "--mkpath",
        "--safe-links",
        "--protect-args",
        *(["--delete"] if mirror else ["--from0", "--files-from=-"]),
        f"--rsh={_format_rsh(ssh_argv)}",
        *(() if mirror else (f"--exclude={pattern}" for pattern in EXCLUDES)),
        "--",
        preview.source.rstrip("/") + "/",
        preview.destination,
    ]
    return tuple(flags)


def build_rsync_download_argv(
    remote_source: str,
    local_staging_dir: Path,
    ssh_argv: Sequence[str],
) -> tuple[str, ...]:
    """Build safe rsync argv array for downloading remote files into local staging."""
    return (
        "rsync",
        "--itemize-changes",
        "--recursive",
        "--perms",
        "--chmod=D700",
        "--safe-links",
        "--protect-args",
        f"--rsh={_format_rsh(ssh_argv)}",
        *(f"--exclude={pattern}" for pattern in EXCLUDES),
        "--",
        remote_source.rstrip("/") + "/",
        str(local_staging_dir) + "/",
    )


def parse_itemize_output(stdout: str) -> tuple[ItemizedChange, ...]:
    """Parse `rsync --itemize-changes` output lines into structured changes."""
    changes: list[ItemizedChange] = []
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split(" ", 1)
        if len(parts) != 2:
            continue
        code, rel_path = parts[0], parts[1].strip()
        if len(code) < 2 or not rel_path or rel_path.endswith("/"):
            continue
        # Only track regular file transfers/changes ('f' in position 1)
        if code[1] != "f":
            continue
        if "+" in code:
            kind = "add"
        elif code[0] in {">", "<", "c"}:
            kind = "update"
        else:
            kind = "meta"
        changes.append(ItemizedChange(code=code, path=rel_path, kind=kind))
    return tuple(changes)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


def compute_manifest_entries(root: Path, files: Sequence[str]) -> tuple[ManifestEntry, ...]:
    """Hash regular files under `root` into canonical manifest-v1 entries (path, size, sha256, mode)."""
    raw: list[ManifestEntry] = []
    for rel in sorted(files):
        target = root / rel
        try:
            info = target.lstat()
        except OSError:
            raise TransportError("workspace file disappeared during manifest hashing") from None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise TransportError("workspace file failed safety revalidation during hashing")
        digest = _sha256_file(target)
        try:
            after = target.lstat()
        except OSError:
            raise TransportError("workspace file disappeared during manifest hashing") from None
        if (after.st_size, after.st_mtime_ns, after.st_mode) != (info.st_size, info.st_mtime_ns, info.st_mode):
            raise TransportError("workspace file changed during manifest hashing")
        raw.append(ManifestEntry(rel, info.st_size, digest, stat.S_IMODE(info.st_mode)))
    try:
        return parse_entries(raw)
    except ManifestError as exc:
        raise TransportError(f"workspace manifest rejected: {exc}") from None


def compute_manifest_digest(root: Path, files: Sequence[str]) -> tuple[str, dict[str, str], int]:
    """Digest of the canonical manifest-v1 bytes (single implementation in workspace_manifest)."""
    entries = compute_manifest_entries(root, files)
    per_file = {entry.path: entry.sha256 for entry in entries}
    return manifest_digest(entries), per_file, sum(entry.size for entry in entries)


def _prepare_pinned_ssh(
    profile: ServerProfile,
    *,
    key_resolver: KeyResolver,
    known_hosts_lines: Sequence[str],
    temp_dir: Path,
) -> tuple[Path, Path, tuple[str, ...]]:
    try:
        resolved_key = key_resolver(profile.key_ref)
    except Exception as exc:
        raise TransportError("failed to resolve ssh key_ref") from exc
    key_path = verify_ssh_key_file(resolved_key)
    pinned_lines = select_pinned_known_hosts(known_hosts_lines, profile.fingerprint)
    known_hosts_file = temp_dir / "known_hosts"
    known_hosts_file.write_text("\n".join(pinned_lines) + "\n", encoding="utf-8")
    os.chmod(known_hosts_file, 0o600)
    ssh_argv = build_ssh_argv(profile, key_file=key_path, known_hosts_file=known_hosts_file)
    return key_path, known_hosts_file, ssh_argv


def _staging_base(root: Path) -> Path:
    return root / _STAGING_DIR_NAME


def _validate_rel_path(rel_path: str) -> Path:
    if not rel_path or rel_path.startswith("/") or "\\" in rel_path or "\0" in rel_path:
        raise TransportError("unsafe relative file path")
    rel = Path(rel_path)
    if ".." in rel.parts or any(not _SAFE_REL_PART.fullmatch(part) for part in rel.parts):
        raise TransportError("unsafe relative file path component")
    if any(fnmatch.fnmatchcase(part.lower(), pattern) for part in rel.parts for pattern in EXCLUDES):
        raise TransportError("excluded file path is not allowed")
    return rel


def dry_run_preview(
    cfg: Config,
    *,
    owner_id: str,
    staging_id: str,
    key_resolver: KeyResolver,
    known_hosts_lines: Sequence[str],
    runner: Runner = subprocess.run,
    timeout: float = 60.0,
) -> DryRunPreviewResult:
    """Execute rsync --dry-run --itemize-changes with pinned host key verification."""
    try:
        preview = offline_upload_preview(cfg, owner_id=owner_id, staging_id=staging_id)
    except PreviewError as exc:
        raise TransportError(str(exc)) from exc
    assert cfg.server is not None
    temp_dir = Path(tempfile.mkdtemp(prefix="harness-sync-", dir=_pick_snapshot_temp_base()))
    try:
        _, _, ssh_argv = _prepare_pinned_ssh(
            cfg.server,
            key_resolver=key_resolver,
            known_hosts_lines=known_hosts_lines,
            temp_dir=temp_dir,
        )
        argv = build_rsync_upload_argv(preview, ssh_argv, dry_run=True)
        try:
            proc = runner(
                list(argv),
                input=preview.files_from_bytes.decode("utf-8"),
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise TransportError("rsync dry-run failed or timed out") from exc
        if proc.returncode != 0:
            raise TransportError(f"rsync dry-run exited with code {proc.returncode}")
        changes = parse_itemize_output(proc.stdout or "")
        added = tuple(c.path for c in changes if c.kind == "add")
        updated = tuple(c.path for c in changes if c.kind == "update")
        raw_lines = tuple(line for line in (proc.stdout or "").splitlines() if line.strip())
        return DryRunPreviewResult(
            preview=preview,
            staging_id=staging_id,
            changes=changes,
            added=added,
            updated=updated,
            raw_lines=raw_lines,
        )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def upload_staging(
    cfg: Config,
    *,
    owner_id: str,
    staging_id: str,
    key_resolver: KeyResolver,
    known_hosts_lines: Sequence[str],
    runner: Runner = subprocess.run,
    timeout: float = 180.0,
    clock: Callable[[], float] = time.time,
) -> WorkspaceRevision:
    """Upload validated workspace snapshot to server staging and record workspace_revision."""
    try:
        preview = offline_upload_preview(cfg, owner_id=owner_id, staging_id=staging_id)
    except PreviewError as exc:
        raise TransportError(str(exc)) from exc
    assert cfg.server is not None
    root = Path(preview.source)
    manifest_sha256, file_hashes, total_bytes = compute_manifest_digest(root, preview.files)

    temp_dir = Path(tempfile.mkdtemp(prefix="harness-upload-", dir=_pick_snapshot_temp_base()))
    try:
        _, _, ssh_argv = _prepare_pinned_ssh(
            cfg.server,
            key_resolver=key_resolver,
            known_hosts_lines=known_hosts_lines,
            temp_dir=temp_dir,
        )
        argv = build_rsync_upload_argv(preview, ssh_argv, dry_run=False)
        try:
            proc = runner(
                list(argv),
                input=preview.files_from_bytes.decode("utf-8"),
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise TransportError("rsync upload failed or timed out") from exc
        if proc.returncode != 0:
            raise TransportError(f"rsync upload exited with code {proc.returncode}")
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    # Re-verify manifest right after upload so concurrent local edits are caught
    post_sha256, _, _ = compute_manifest_digest(root, preview.files)
    if post_sha256 != manifest_sha256:
        raise TransportError("workspace files changed during upload; snapshot rejected")

    revision_id = f"rev-{staging_id}-{manifest_sha256[:12]}"
    rev = WorkspaceRevision(
        revision=revision_id,
        server_id=cfg.server.server_id,
        owner_id=owner_id,
        staging_id=staging_id,
        manifest_sha256=manifest_sha256,
        files_count=len(preview.files),
        total_bytes=total_bytes,
        destination=preview.destination,
        created_at=clock(),
        file_hashes=file_hashes,
    )
    _save_local_revision(root, rev)
    return rev


class SourceChanged(TransportError):
    """The local source differs from the previewed snapshot: an explicit outcome, never a silent re-read."""


@dataclass(frozen=True)
class SourceSnapshot:
    """Immutable private copy of exactly the previewed transfer set, plus its manifest-v1 evidence.

    Upload reads only this copy, so later edits of the workspace cannot change what is sent; they are
    reported by `check_source_unchanged` as `SourceChanged` instead.
    """

    directory: Path
    entries: tuple[ManifestEntry, ...]
    manifest_sha256: str
    files_count: int
    total_bytes: int
    owner_id: str
    staging_id: str

    @property
    def files(self) -> tuple[str, ...]:
        return tuple(entry.path for entry in self.entries)

    def register_payload(self, node_id: str) -> dict[str, Any]:
        return register_payload(node_id, self.entries)

    def verify_intact(self) -> None:
        """Re-hash the private copy: it must still be byte-for-byte what was previewed."""
        try:
            digest, _, _ = compute_manifest_digest(self.directory, self.files)
            actual = compute_manifest_entries(self.directory, self.files)
        except TransportError:
            raise TransportError("snapshot copy is no longer intact") from None
        if digest != self.manifest_sha256 or actual != self.entries or _tree_files(self.directory) != set(self.files):
            raise TransportError("snapshot copy is no longer intact")

    def check_source_unchanged(self, cfg: Config) -> None:
        """Compare the live source (same exclusions) with the snapshot; any difference is `SourceChanged`."""
        try:
            preview = offline_upload_preview(cfg, owner_id=self.owner_id, staging_id=self.staging_id)
        except PreviewError as exc:
            raise TransportError(str(exc)) from exc
        if preview.files != self.files:
            raise SourceChanged("local source file set changed since preview")
        try:
            live = compute_manifest_entries(Path(preview.source), preview.files)
        except TransportError as exc:
            raise SourceChanged("local source changed since preview") from exc
        if live != self.entries:
            raise SourceChanged("local source content changed since preview")

    def cleanup(self) -> None:
        _remove_tree(self.directory)


def _tree_files(base: Path) -> set[str]:
    found: set[str] = set()
    for dirpath, _, names in os.walk(base):
        found.update((Path(dirpath) / name).relative_to(base).as_posix() for name in names)
    return found


_SNAPSHOT_MIN_FREE = 256 * 1024 * 1024


def _pick_snapshot_temp_base(
    candidates: Sequence[Path] | None = None, *, min_free: int = _SNAPSHOT_MIN_FREE
) -> Path:
    """Pick a writable temp base with room for the private snapshot copy.

    The default temp dir can be a small tmpfs shared by parallel sessions; once it fills up
    the snapshot copy fails with ENOSPC. Prefer the first candidate that is both writable and
    has at least ``min_free`` bytes free, falling back to the default candidate when none do
    so behaviour is unchanged while there is room.
    """
    choices = list(candidates) if candidates is not None else [Path(tempfile.gettempdir()), Path("/var/tmp")]
    fallback = choices[0] if choices else Path(tempfile.gettempdir())
    for base in choices:
        try:
            base.mkdir(parents=True, exist_ok=True)
            if shutil.disk_usage(base).free < min_free:
                continue
            probe = base / f".harness-tmp-probe-{os.getpid()}-{time.time_ns()}"
            probe.touch()
            probe.unlink()
            return base
        except OSError:
            continue
    return fallback


def _remove_tree(path: Path) -> None:
    def fix(func, target, _exc):
        try:
            os.chmod(Path(target).parent, 0o700)
            os.chmod(target, 0o700)
            func(target)
        except OSError:
            pass

    shutil.rmtree(path, onerror=fix)


def _copy_source_file(root: Path, rel: str, dest: Path) -> ManifestEntry:
    """Copy one regular file through anchored descriptors; the source must be stable while it is read."""
    rel_path = _validate_rel_path(rel)
    try:
        parent = _local_parent(root, rel_path)
    except OSError:
        raise SourceChanged("local source changed during snapshot") from None
    try:
        try:
            fd = os.open(rel_path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        except OSError:
            raise SourceChanged("local source changed during snapshot") from None
    finally:
        os.close(parent)
    digest = hashlib.sha256()
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise SourceChanged("local source changed during snapshot")
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        out = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        size = 0
        try:
            with os.fdopen(out, "wb", closefd=False) as sink:
                while chunk := stream.read(1 << 16):
                    size += len(chunk)
                    digest.update(chunk)
                    sink.write(chunk)
            os.fsync(out)
            after = os.fstat(stream.fileno())
            key = (before.st_size, before.st_mtime_ns, before.st_ctime_ns, before.st_mode)
            if key != (after.st_size, after.st_mtime_ns, after.st_ctime_ns, after.st_mode) or size != before.st_size:
                raise SourceChanged("local source file changed while it was copied")
            os.fchmod(out, stat.S_IMODE(before.st_mode))
        finally:
            os.close(out)
    return ManifestEntry(rel, size, digest.hexdigest(), stat.S_IMODE(before.st_mode))


def snapshot_source(cfg: Config, *, owner_id: str, staging_id: str) -> SourceSnapshot:
    """Preview + immutable local copy: the exact transfer set, hashed from the bytes that were copied."""
    try:
        preview = offline_upload_preview(cfg, owner_id=owner_id, staging_id=staging_id)
    except PreviewError as exc:
        raise TransportError(str(exc)) from exc
    root = Path(preview.source)
    try:
        base = Path(tempfile.mkdtemp(prefix="harness-snapshot-", dir=_pick_snapshot_temp_base()))
    except OSError as exc:
        raise TransportError("local upload snapshot staging is unavailable") from exc
    try:
        raw = [_copy_source_file(root, rel, base / rel) for rel in preview.files]
        try:
            entries = parse_entries(raw)
        except ManifestError as exc:
            raise TransportError(f"workspace manifest rejected: {exc}") from None
        snapshot = SourceSnapshot(
            directory=base, entries=entries, manifest_sha256=manifest_digest(entries), files_count=len(entries),
            total_bytes=sum(entry.size for entry in entries), owner_id=owner_id, staging_id=staging_id,
        )
        snapshot.check_source_unchanged(cfg)  # a file added/removed/edited while copying is not a snapshot
        return snapshot
    except BaseException:
        _remove_tree(base)
        raise


@dataclass(frozen=True)
class TransportTarget:
    """Server-issued descriptor after comparison with the selected owner profile."""

    destination: str
    staging_id: str
    staging_locator: str
    credential_resolver: str
    node_id: str


def resolve_transport_descriptor(profile: ServerProfile, descriptor: Mapping[str, Any]) -> TransportTarget:
    """Accept a v1 descriptor only if it names exactly the node, host key and endpoint of the owner profile.

    The profile stays the owner of the pinned fingerprint and the key reference; the descriptor can neither
    widen them nor move the transfer to another host. Any difference is a hard refusal.
    """
    if not isinstance(descriptor, Mapping):
        raise TransportError("transport descriptor is malformed")
    expected_keys = {"version", "node_id", "host", "user", "port", "fingerprint", "staging_locator",
                     "staging_id", "credential_resolver"}
    if set(descriptor) != expected_keys or descriptor.get("version") != 1:
        raise TransportError("transport descriptor has unsupported shape or version")
    try:
        node_id = profile.require_node_id()
        host = host_address(descriptor["host"])
        fingerprint = host_fingerprint(descriptor["fingerprint"])
        staging_id = label(descriptor["staging_id"], "staging_id")
    except (ProfileError, TypeError) as exc:
        raise TransportError(f"transport descriptor rejected: {exc}") from None
    port = descriptor["port"]
    if (descriptor["node_id"] != node_id or host != profile.host or descriptor["user"] != profile.user
            or type(port) is not int or port != profile.port or fingerprint != profile.fingerprint):
        raise TransportError("transport descriptor does not match the selected owner profile")
    locator = descriptor["staging_locator"]
    parts = locator.split("/") if isinstance(locator, str) else []
    try:
        ok = (len(parts) == 3 and parts[2] == staging_id and parts[0] == str(UUID(parts[0]))
              and parts[1] == node_id and staging_id.startswith("stg-") and len(staging_id) == 36)
    except ValueError:
        ok = False
    if not ok:
        raise TransportError("transport descriptor staging locator is invalid")
    resolver = descriptor["credential_resolver"]
    if not isinstance(resolver, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", resolver):
        raise TransportError("transport descriptor credential resolver is invalid")
    destination = f"{profile.rsync_address}:{profile.workspace}/staging/{locator}/"
    return TransportTarget(destination, staging_id, locator, resolver, node_id)


@dataclass(frozen=True)
class TransferResult:
    """What the transport itself established. This is never server verification."""

    staging_id: str
    destination: str
    manifest_sha256: str
    files_count: int
    total_bytes: int
    changes: tuple[ItemizedChange, ...]


def _check_transfer_policy(argv: Sequence[str], target: TransportTarget) -> None:
    """Hand the finished argv to the integrated dontdo guard; never substitute a local copy of the policy."""
    try:
        from dontdo.guards.base import GuardViolation
        from dontdo.guards.harness_workspace import check_rsync_upload_argv
    except ImportError:
        raise TransportError(
            "transfer policy requires the integrated dontdo package; install dontdo/ from the same swarmdeck snapshot"
        ) from None
    try:
        check_rsync_upload_argv(argv, destination=target.destination, expected_staging_locator=target.staging_locator)
    except GuardViolation as violation:
        raise TransportError(f"transfer refused by policy: {violation.rule}") from None


_MKPATH_RACE_ATTEMPTS = 4


def upload_snapshot(
    cfg: Config,
    snapshot: SourceSnapshot,
    target: TransportTarget,
    *,
    key_resolver: KeyResolver,
    known_hosts_lines: Sequence[str],
    runner: Runner = subprocess.run,
    timeout: float = 180.0,
) -> TransferResult:
    """Mirror the snapshot copy into this upload's own server staging over the pinned host key.

    Content is compared by checksum, leftovers are deleted from this staging only, and the snapshot is
    re-hashed before and after the transfer. rsync exit 0 only means the process finished; the server's
    verify is the only evidence that the staged bytes are right.
    """
    if cfg.server is None:
        raise TransportError("server: a validated profile is required")
    snapshot.verify_intact()
    try:
        preview = offline_upload_preview(cfg, owner_id=snapshot.owner_id, staging_id=snapshot.staging_id)
    except PreviewError as exc:
        raise TransportError(str(exc)) from exc
    preview = replace(preview, source=str(snapshot.directory), destination=target.destination, files=snapshot.files)
    temp_dir = Path(tempfile.mkdtemp(prefix="harness-upload-", dir=_pick_snapshot_temp_base()))
    try:
        _, _, ssh_argv = _prepare_pinned_ssh(
            cfg.server, key_resolver=key_resolver, known_hosts_lines=known_hosts_lines, temp_dir=temp_dir,
        )
        argv = build_rsync_upload_argv(preview, ssh_argv, dry_run=False, mirror=True)
        _check_transfer_policy(argv, target)
        for attempt in range(_MKPATH_RACE_ATTEMPTS):
            try:
                proc = runner(list(argv), capture_output=True, text=True, timeout=timeout, check=False)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise TransportError("rsync upload failed or timed out") from exc
            if proc.returncode == 0:
                break
            # Two uploads that create the same parent directories (--mkpath) at the same moment can make
            # rsync fail with "mkdir ... File exists" (exit 11). The mirror into this upload's own staging
            # is idempotent, so exactly that signature is retried a bounded number of times.
            if not (proc.returncode == 11 and "File exists" in str(proc.stderr or "")
                    and attempt + 1 < _MKPATH_RACE_ATTEMPTS):
                raise TransportError(f"rsync upload exited with code {proc.returncode}")
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    snapshot.verify_intact()
    return TransferResult(
        staging_id=target.staging_id, destination=target.destination, manifest_sha256=snapshot.manifest_sha256,
        files_count=snapshot.files_count, total_bytes=snapshot.total_bytes,
        changes=parse_itemize_output(proc.stdout or ""),
    )


def _save_local_revision(root: Path, rev: WorkspaceRevision) -> Path:
    """Publish the revision atomically: a reader sees either the old file or the complete new one.

    The temporary file is created uniquely in the same directory, flushed to disk and only then
    renamed over the receipt. A failure before the rename leaves no revision and no stray temp
    file; that keeps a failed upload from being mistaken for a published ``workspace_revision``.
    """
    revs_dir = _staging_base(root) / "revisions"
    revs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = revs_dir / f"{rev.staging_id}.json"
    # HEAD: symlink-safe directory resolution before writing the receipt.
    _root(str(revs_dir))
    # master: unique temp file + fsync + atomic rename + directory fsync, with a
    # TransportError instead of leaking a half-published revision on failure.
    fd, temp_name = tempfile.mkstemp(prefix=f".{rev.staging_id}-", suffix=".tmp", dir=revs_dir)
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(rev.to_dict(), stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    except BaseException as exc:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass
        if isinstance(exc, Exception):
            raise TransportError("failed to publish workspace revision") from exc
        raise
    try:
        directory = os.open(revs_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError:
        pass
    return path


def load_local_revision(root: Path, staging_id: str) -> WorkspaceRevision | None:
    try:
        label(staging_id, "staging_id")
    except ProfileError:
        raise TransportError("staging: invalid identifier") from None
    path = _staging_base(root) / "revisions" / f"{staging_id}.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return WorkspaceRevision(
            revision=str(data["revision"]),
            server_id=str(data["server_id"]),
            owner_id=str(data["owner_id"]),
            staging_id=str(data["staging_id"]),
            manifest_sha256=str(data["manifest_sha256"]),
            files_count=int(data["files_count"]),
            total_bytes=int(data["total_bytes"]),
            destination=str(data["destination"]),
            created_at=float(data["created_at"]),
            file_hashes=dict(data.get("file_hashes") or {}),
            manifest_format=str(data.get("manifest_format") or LEGACY_MANIFEST_FORMAT),
            result_hashes=dict(data["result_hashes"]) if "result_hashes" in data else None,
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise TransportError("corrupted local revision metadata") from exc


def load_revision_baseline(
    cfg: Config,
    root: Path,
    staging_id: str,
    *,
    owner_id: str,
) -> Mapping[str, str] | None:
    """Baseline hashes from the local receipt, bound to this owner/server/staging.

    A receipt is local evidence, never a server registry ref. Using one that belongs to
    another owner, another server or another staging would silently convert a three-way
    conflict into a clean apply, so a mismatch is refused before any diff or write.
    """
    rev = _load_bound_revision(cfg, root, staging_id, owner_id=owner_id)
    return rev.file_hashes if rev is not None else None


def _load_bound_revision(
    cfg: Config, root: Path, staging_id: str, *, owner_id: str,
) -> WorkspaceRevision | None:
    rev = load_local_revision(root, staging_id)
    if rev is None:
        return None
    if rev.staging_id != staging_id or rev.owner_id != owner_id:
        raise TransportError("local revision belongs to another owner or staging")
    profile = cfg.server
    if profile is None or rev.server_id != profile.server_id:
        raise TransportError("local revision belongs to another server")
    # Destination and counts intentionally differ by receipt kind: an upload receipt names
    # the staging path and all files, a result receipt names the remote result path and only
    # the touched base hashes. Only identity bindings and hash shape are universal.
    hashes = rev.file_hashes
    digest_pattern = r"[0-9a-f]{64}"
    if re.fullmatch(digest_pattern, rev.manifest_sha256) is None or any(
        not isinstance(value, str) or re.fullmatch(digest_pattern, value) is None
        for value in hashes.values()
    ):
        raise TransportError("corrupted local revision metadata")
    return rev


def _baseline_receipt_digest(rev: WorkspaceRevision | None) -> str | None:
    if rev is None:
        return None
    evidence = rev.to_dict()
    # A retry can rewrite a receipt for the same content with a new timestamp.
    del evidence["created_at"]
    return hashlib.sha256(json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# master: reject_excluded lets the download path refuse excluded/unsafe filenames;
# the body below already consults it, so the signature must stay on the master side.
def _scan_safe_tree(base: Path, *, reject_excluded: bool = False) -> list[str]:
    files: list[str] = []

    def visit(directory: Path) -> None:
        for entry in sorted(directory.iterdir(), key=lambda p: p.name):
            name = entry.name
            if any(fnmatch.fnmatchcase(name.lower(), pattern) for pattern in EXCLUDES):
                if reject_excluded:
                    raise TransportError("excluded entry in downloaded staging tree")
                continue
            if not _SAFE_REL_PART.fullmatch(name):
                raise TransportError("unsafe filename in downloaded staging tree")
            info = entry.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise TransportError("symlinks are rejected in downloaded staging tree")
            if stat.S_ISDIR(info.st_mode):
                visit(entry)
            elif stat.S_ISREG(info.st_mode):
                if info.st_nlink != 1:
                    raise TransportError("hardlinked files are rejected in downloaded staging tree")
                files.append(entry.relative_to(base).as_posix())
            else:
                raise TransportError("special files are rejected in downloaded staging tree")

    if base.exists():
        visit(base)
    return files


def _rename_download_tree(final: Path, incoming: Path, *, exchange: bool = False) -> None:
    """Publish with renameat2, or refuse rather than falling back to a racy rename."""
    final.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        _atomic_rename(-100, str(incoming), -100, str(final), 2 if exchange else 1)
    except TransportError as exc:
        raise TransportError("atomic download publication requires Linux renameat2") from exc
    except OSError as exc:
        if exc.errno in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
            raise TransportError("filesystem does not support atomic download publication") from exc
        raise


def _publish_download_tree(final: Path, incoming: Path) -> None:
    """A failed re-download leaves the previous tree at its original path."""
    if final.is_symlink() or (final.exists() and not final.is_dir()):
        raise TransportError("local download staging is not a directory")
    if final.is_dir():
        _rename_download_tree(final, incoming, exchange=True)
        # The old tree is now in the private incoming directory; the caller cleans it up.
    else:
        _publish_new_download_tree(final, incoming)


def _publish_new_download_tree(final: Path, incoming: Path) -> None:
    try:
        _rename_download_tree(final, incoming)
    except FileExistsError as exc:
        raise TransportError("local download staging already exists; use a new staging id") from exc


def download_staging(
    cfg: Config,
    *,
    owner_id: str,
    staging_id: str,
    key_resolver: KeyResolver,
    known_hosts_lines: Sequence[str],
    runner: Runner = subprocess.run,
    timeout: float = 180.0,
) -> DownloadResult:
    """Download server staging into a private incoming tree, then publish it atomically.

    The transfer never writes into `.harness-staging/downloads/<staging_id>` directly. Bytes land
    in `.harness-staging/incoming/dl-*`, are scanned for symlinks/specials and hashed, and only a
    complete tree is renamed into place. If a download fails midway an earlier good copy is left
    untouched, so there is no partial staging to diff against and no data loss on re-download.
    HEAD's retry guarantee ("a complete download; an interrupted retry leaves the previous tree
    intact") is kept by _publish_download_tree's atomic exchange below.
    """
    try:
        preview = offline_upload_preview(cfg, owner_id=owner_id, staging_id=staging_id)
    except PreviewError as exc:
        raise TransportError(str(exc)) from exc
    assert cfg.server is not None
    root = Path(preview.source)
    final_dir = _staging_base(root) / "downloads" / staging_id
    incoming_base = _staging_base(root) / "incoming"
    incoming_base.mkdir(parents=True, exist_ok=True, mode=0o700)
    incoming_dir = Path(tempfile.mkdtemp(prefix="dl-", dir=incoming_base))
    try:
        _receive_download(cfg.server, preview.destination, incoming_dir,
                          key_resolver, known_hosts_lines, runner, timeout)
        files = _scan_safe_tree(incoming_dir, reject_excluded=True)
        _, hashes, _ = compute_manifest_digest(incoming_dir, files)
        _publish_download_tree(final_dir, incoming_dir)
    except OSError as exc:
        raise TransportError("failed to stage or publish download") from exc
    finally:
        if incoming_dir.is_dir() and not incoming_dir.is_symlink():
            _remove_tree(incoming_dir)
    return DownloadResult(
        staging_id=staging_id,
        local_staging_dir=str(final_dir),
        source=preview.destination,
        files=tuple(files),
        file_hashes=hashes,
    )


# HEAD: symlink-safe atomic publish helper (dirfd-based; used by older callers/tests).
def _publish_download(incoming: Path, target: Path, *, replace: bool = True) -> None:
    """Publish only a complete tree, optionally refusing any existing target."""
    try:
        # _local_parent opens every path component without following symlinks.
        src_fd = _local_parent(Path(incoming.anchor), incoming.relative_to(incoming.anchor))
        try:
            dst_fd = _local_parent(Path(target.anchor), target.relative_to(target.anchor))
            try:
                if not replace:
                    _atomic_rename(src_fd, incoming.name, dst_fd, target.name, 1)  # RENAME_NOREPLACE
                    return
                try:
                    os.rename(incoming.name, target.name, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
                except OSError as exc:
                    if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                        raise
                    _atomic_rename(src_fd, incoming.name, dst_fd, target.name, 2)  # RENAME_EXCHANGE
            finally:
                os.close(dst_fd)
        finally:
            os.close(src_fd)
    except OSError as exc:
        if not replace and exc.errno == errno.EEXIST:
            raise TransportError("local download staging already exists; use a new staging id") from exc
        raise TransportError("could not publish downloaded staging atomically") from exc


# master: pinned-SSH receive into a private incoming directory.
def _receive_download(
    profile: ServerProfile, source: str, incoming: Path, key_resolver: KeyResolver,
    known_hosts_lines: Sequence[str], runner: Runner, timeout: float,
) -> None:
    with tempfile.TemporaryDirectory(prefix="harness-download-", dir=_pick_snapshot_temp_base()) as scratch:
        _, _, ssh_argv = _prepare_pinned_ssh(
            profile, key_resolver=key_resolver, known_hosts_lines=known_hosts_lines, temp_dir=Path(scratch),
        )
        argv = build_rsync_download_argv(source, incoming, ssh_argv)
        try:
            proc = runner(list(argv), capture_output=True, text=True, timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise TransportError("rsync download failed or timed out") from exc
        if proc.returncode != 0:
            raise TransportError(f"rsync download exited with code {proc.returncode}")


def _check_result_source(profile: Any, remote_source: str) -> None:
    """The result path must sit strictly below the selected workspace, compared by path components.

    A string prefix is not enough: `..`/`.` segments, empty segments (`//`) and a sibling such as `/srv/wsX/`
    would all pass it. Only absolute, normalised paths under `<workspace>/<something>` are accepted.
    """
    prefix = f"{profile.rsync_address}:"  # an IPv6 address contains ':' itself, so never split on the first one
    path = remote_source[len(prefix):]
    if not remote_source.startswith(prefix) or not path.startswith("/") or "\0" in path or "\\" in path:
        raise TransportError("result source is outside the selected server workspace")
    base = [p for p in str(profile.workspace).split("/") if p]
    parts = path.split("/")[1:]
    if parts and parts[-1] == "":
        parts = parts[:-1]  # one trailing slash is the normal rsync directory form
    if any(p in ("", ".", "..") for p in parts) or len(parts) <= len(base) or parts[: len(base)] != base:
        raise TransportError("result source is outside the selected server workspace")


def download_verified_result(
    cfg: Config,
    *,
    owner_id: str,
    staging_id: str,
    remote_source: str,
    expected: Sequence[ManifestEntry],
    key_resolver: KeyResolver,
    known_hosts_lines: Sequence[str],
    runner: Runner = subprocess.run,
    timeout: float = 180.0,
    reuse_existing: bool = False,
) -> DownloadResult:
    """Fetch a server result into a NEW local staging and publish only after its manifest matches.

    `expected` is the server-issued result manifest (B1); this module does not invent where it comes from.
    Bytes land in a private incoming directory, are scanned (no symlinks/specials), and compared by path,
    size, sha256 and mode with `expected`; only then is the directory renamed to `downloads/<staging_id>`, which is
    what `compute_local_diff` reads. An existing downloads directory is never overwritten.
    """
    try:
        preview = offline_upload_preview(cfg, owner_id=owner_id, staging_id=staging_id)
    except PreviewError as exc:
        raise TransportError(str(exc)) from exc
    assert cfg.server is not None
    profile = cfg.server
    _check_result_source(profile, remote_source)
    try:
        wanted = parse_entries(expected)
    except ManifestError as exc:
        raise TransportError(f"result manifest rejected: {exc}") from None
    root = Path(preview.source)
    final = _staging_base(root) / "downloads" / staging_id
    # HEAD: reuse_existing is the idempotent retry — verify bytes already on disk.
    # master: os.path.lexists covers both exists() and is_symlink() (the refused case).
    if os.path.lexists(final):
        if reuse_existing:
            try:
                existing = _root(str(final))
                files = _scan_safe_tree(existing)
                entries = compute_manifest_entries(existing, files)
            except (OSError, PreviewError) as exc:
                raise TransportError("could not verify existing local result staging") from exc
            if entries != wanted:
                raise TransportError("existing local result staging does not match the server manifest")
            return DownloadResult(staging_id, str(final), remote_source, tuple(files),
                                  {e.path: e.sha256 for e in entries})
        raise TransportError("local download staging already exists; use a new staging id")
    incoming_base = _staging_base(root) / "incoming"
    incoming_base.mkdir(parents=True, exist_ok=True, mode=0o700)
    incoming = Path(tempfile.mkdtemp(prefix="dl-", dir=incoming_base))
    try:
        _receive_download(profile, remote_source, incoming, key_resolver, known_hosts_lines, runner, timeout)
        files = _scan_safe_tree(incoming, reject_excluded=True)
        entries = compute_manifest_entries(incoming, files)
        if entries != wanted:
            raise TransportError("downloaded result does not match the server manifest")
        # HEAD: ensure the parent exists; master: renameat2 RENAME_NOREPLACE publication.
        final.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _publish_new_download_tree(final, incoming)
        return DownloadResult(
            staging_id=staging_id, local_staging_dir=str(final), source=remote_source,
            files=tuple(files), file_hashes={e.path: e.sha256 for e in entries},
        )
    except OSError as exc:
        raise TransportError("failed to stage or publish download") from exc
    finally:
        if incoming.is_dir() and not incoming.is_symlink():
            _remove_tree(incoming)


@dataclass(frozen=True)
class RunResultDownload:
    """Проверенно скачанный результат прогона; удаления только сообщаются (применяет их вызывающий через diff)."""

    download: DownloadResult
    deleted: tuple[str, ...]
    result_digest: str
    run_id: str


def download_run_result(
    cfg: Config,
    *,
    owner_id: str,
    result: RunResult,
    staging_id: str,
    key_resolver: KeyResolver,
    known_hosts_lines: Sequence[str],
    runner: Runner = subprocess.run,
    timeout: float = 180.0,
    reuse_existing: bool = False,
) -> RunResultDownload:
    """Скачать файлы результата серверного прогона в новый staging через `download_verified_result`.

    Путь, размер, sha256 и права скачанных файлов сверяются там же с `result.files`. Пустой результат
    (ничего не изменено, только удаления) идёт тем же путём: ожидаемое множество пусто, staging создаётся пустым.
    """
    if not isinstance(result, RunResult):
        raise TransportError("run result is not a validated RunResult")
    if cfg.server is None:
        raise TransportError("server: a validated profile is required")
    try:
        # Повторная проверка согласованности: объект мог быть собран вручную или изменён копированием.
        parse_entries(result.files)
        if manifest_digest(result.files) != result.result_digest:
            raise ManifestError("digest")
    except ManifestError:
        raise TransportError("run result manifest is inconsistent") from None
    profile = cfg.server
    parts = result.remote_path.split("/")
    if (len(parts) != 5 or parts[0] != "results" or parts[4] != "files" or parts[3] != result.run_id
            or any(p in ("", ".", "..") or "\\" in p or "\0" in p for p in parts)):
        raise TransportError("run result remote path rejected")
    remote_source = f"{profile.rsync_address}:{profile.workspace}/{result.remote_path}/"
    downloaded = download_verified_result(
        cfg, owner_id=owner_id, staging_id=staging_id, remote_source=remote_source, expected=result.files,
        key_resolver=key_resolver, known_hosts_lines=known_hosts_lines, runner=runner, timeout=timeout,
        reuse_existing=reuse_existing,
    )
    return RunResultDownload(downloaded, tuple(result.deleted), result.result_digest, result.run_id)


def _local_parent(root: Path, rel: Path, *, create: bool = False) -> int:
    """Open an anchored parent directory, including for absent leaf files."""
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in rel.parts[:-1]:
            if create:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _local_image(root: Path, rel: Path) -> tuple[bytes | None, int | None]:
    """Read bytes and mode from the same regular-file descriptor."""
    try:
        parent = _local_parent(root, rel)
    except FileNotFoundError:
        return None, None
    try:
        return _image_at(parent, rel.name)
    finally:
        os.close(parent)


def _image_at(parent: int, name: str) -> tuple[bytes | None, int | None]:
    """Read the image through the exact directory descriptor used for mutation."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except FileNotFoundError:
        return None, None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise TransportError("file image is no longer a regular independent file")
        data = stream.read()
        after = os.fstat(stream.fileno())
        if (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode) != (
            after.st_size, after.st_mtime_ns, after.st_ctime_ns, after.st_mode
        ):
            raise TransportError("file changed while reading image")
        return data, stat.S_IMODE(after.st_mode)


def _cfg_path_allowed(cfg: Config, root: Path, rel: str) -> bool:
    """Load the integrated guard only for operations, never substitute policy."""
    try:
        from dontdo.guards.files import sync_path_allowed
    except ImportError as exc:
        raise TransportError(
            "sync path validation requires the integrated dontdo package; "
            "install dontdo/ from the same swarmdeck snapshot"
        ) from exc
    return sync_path_allowed(
        root, rel, session_dir=cfg.session.dir,
        key_files=(cfg.model.key_file, cfg.notify.key_file if cfg.notify else None),
        exclusions=EXCLUDES,
    )


def _require_cfg_path(cfg: Config, root: Path, rel: str) -> None:
    if not _cfg_path_allowed(cfg, root, rel):
        raise TransportError("path is excluded by current sync configuration")


def _image_hash(data: bytes | None) -> str | None:
    return hashlib.sha256(data).hexdigest() if data is not None else None


def _unified_image_diff(local: bytes | None, remote: bytes | None, rel: str) -> str:
    from harness.safety import redact

    if local == remote:
        return ""
    try:
        if b"\0" in (local or b"") or b"\0" in (remote or b""):
            raise UnicodeDecodeError("utf-8", b"\0", 0, 1, "binary")
        before = (local or b"").decode("utf-8").splitlines(keepends=True)
        after = (remote or b"").decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError:
        return f"Binary file {rel} differs\n"
    return redact("".join(difflib.unified_diff(
        before, after, fromfile=f"a/{rel}" if local is not None else "/dev/null",
        tofile=f"b/{rel}" if remote is not None else "/dev/null",
    )))


def compute_local_diff(
    cfg: Config,
    *,
    owner_id: str,
    staging_id: str,
    base_hashes: Mapping[str, str] | None = None,
) -> DiffReport:
    """Compare base/local/remote, treating absence as a first-class file state.

    `local_only` includes one-sided local edits/deletions. Without a baseline,
    remote absence is not evidence of a deletion. Base hashes describe content,
    not permissions; modes are captured for apply revalidation and rollback.
    """
    try:
        preview = offline_upload_preview(cfg, owner_id=owner_id, staging_id=staging_id)
    except PreviewError as exc:
        raise TransportError(str(exc)) from exc
    root = Path(preview.source)
    staging_dir = _staging_base(root) / "downloads" / staging_id
    if not staging_dir.is_dir():
        raise TransportError(f"downloaded staging directory not found for {staging_id}")

    rev = _load_bound_revision(cfg, root, staging_id, owner_id=owner_id)
    if base_hashes is None and rev is not None:
        base_hashes = rev.file_hashes

    # _root also reuses the existing component validation for internal staging.
    staging_dir = _root(str(staging_dir))
    remote_files = _scan_safe_tree(staging_dir)
    expected_result = rev.result_hashes if rev is not None else None
    if expected_result is not None and set(remote_files) != set(expected_result):
        raise TransportError("local result staging does not match the saved server manifest")
    all_paths = sorted(set(remote_files) | set(preview.files) | set(base_hashes or {}))
    entries: list[FileDiffEntry] = []

    for rel in all_paths:
        if not _cfg_path_allowed(cfg, root, rel):
            continue
        path = _validate_rel_path(rel)
        local, local_mode = _local_image(root, path)
        remote, remote_mode = _local_image(staging_dir, path)
        l_hash = _image_hash(local)
        r_hash = _image_hash(remote)
        if expected_result is not None and r_hash != expected_result.get(rel):
            raise TransportError("local result staging does not match the saved server manifest")
        b_hash = base_hashes.get(rel) if base_hashes is not None else None
        if l_hash == r_hash:
            status = "unchanged"
        elif base_hashes is not None:
            if r_hash == b_hash:
                status = "local_only"
            elif l_hash == b_hash:
                status = "deleted" if r_hash is None else "added" if l_hash is None else "modified"
            else:
                status = "conflict"
        else:
            status = "local_only" if r_hash is None else "added" if l_hash is None else "conflict"
        entries.append(
            FileDiffEntry(
                path=rel,
                status=status,
                local_sha256=l_hash,
                remote_sha256=r_hash,
                base_sha256=b_hash,
                unified_diff=_unified_image_diff(local, remote, rel),
                local_mode=local_mode,
                remote_mode=remote_mode,
            )
        )

    return DiffReport(
        staging_id=staging_id,
        workspace_root=str(root),
        staging_dir=str(staging_dir),
        entries=tuple(entries),
        baseline_receipt_sha256=_baseline_receipt_digest(rev),
    )


def apply_local_diff(
    cfg: Config,
    *,
    owner_id: str,
    staging_id: str,
    selected_files: Sequence[str] | None = None,
    base_hashes: Mapping[str, str] | None = None,
    report: DiffReport | None = None,
) -> ApplyResult:
    """Apply a selected set after revalidating both sides of the reviewed diff.

    Pass `report` to bind apply to a previous preview. Without it a fresh report
    is computed. Remote deletions require explicit selection. Every mutation has
    a durable pre/post image receipt; rollback_local_diff consumes its ID.
    """
    try:
        preview = offline_upload_preview(cfg, owner_id=owner_id, staging_id=staging_id)
        root = Path(preview.source)
        staging_dir = _root(str(_staging_base(root) / "downloads" / staging_id))
        if report is None:
            report = compute_local_diff(
                cfg, owner_id=owner_id, staging_id=staging_id, base_hashes=base_hashes,
            )
        if (report.staging_id, report.workspace_root, report.staging_dir) != (
            staging_id, str(root), str(staging_dir)
        ):
            raise TransportError("diff report does not match this workspace/staging")
        wanted = set(selected_files) if selected_files is not None else {e.path for e in report.entries}
        if wanted - {e.path for e in report.entries}:
            raise TransportError("selected file is absent from diff report")
        entries = [e for e in report.entries if e.path in wanted]
        for entry in entries:
            _require_cfg_path(cfg, root, entry.path)
        images = {e.path: _revalidate_entry(root, staging_dir, e) for e in entries}
        rev = _load_bound_revision(cfg, root, staging_id, owner_id=owner_id)
        if report.baseline_receipt_sha256 != _baseline_receipt_digest(rev):
            raise TransportError("local revision changed since diff; recompute the diff")
    except (OSError, PreviewError) as exc:
        raise TransportError("local diff revalidation failed") from exc
    applied: list[str] = []
    conflict_copies: list[str] = []
    skipped: list[str] = []
    conflicts: list[str] = []
    operations: list[dict[str, Any]] = []
    for entry in entries:
        if entry.status in {"unchanged", "local_only"} or (
            entry.status == "deleted" and selected_files is None
        ):
            skipped.append(entry.path)
            continue
        local, remote = images[entry.path]
        target = entry.path
        before = local
        if entry.status == "conflict":
            conflicts.append(entry.path)
            # Remote deletion is represented by absence in the report/receipt,
            # never by an empty file pretending to contain a remote version.
            if remote[0] is None:
                skipped.append(entry.path)
                continue
            rel = _validate_rel_path(entry.path)
            conflict_rel = rel.with_name(f"{rel.name}.conflict-{staging_id}")
            target = conflict_rel.as_posix()
            _require_cfg_path(cfg, root, target)
            before = _local_image(root, _validate_rel_path(target))
            if before == remote:
                skipped.append(entry.path)
                continue
            if before[0] is not None or target in wanted:
                raise TransportError("conflict copy already exists or overlaps selected set")
        elif entry.status not in {"added", "modified", "deleted"}:
            raise TransportError("unknown diff status")
        operations.append({
            "path": target, "source": entry.path,
            "before": _pack_image(before), "after": _pack_image(remote),
            "conflict": entry.status == "conflict",
        })

    if not operations:
        return ApplyResult(staging_id, (), (), tuple(skipped), conflicts=tuple(conflicts))
    _probe_atomic_rename(root)
    from dontdo.guards.space import require_free_space

    receipt = {"version": 1, "staging_id": staging_id, "workspace_root": str(root),
               "operations": operations, "rolled_back": False, "restored": [], "attempted": [],
               "selected": [{"path": e.path, "status": e.status,
                             "local": _pack_image(images[e.path][0]),
                             "remote": _pack_image(images[e.path][1])} for e in entries]}
    require_free_space(root, need_bytes=2 * len(json.dumps(receipt).encode("utf-8")) + sum(
        len(images[op["source"]][1][0] or b"") for op in operations
    ), need_inodes=2 * len(operations) + sum(len(Path(op["path"]).parts) for op in operations) + 4)
    journal_dir = _local_journal_dir(root)
    receipt_path = journal_dir / "receipt.json"
    _write_local_receipt(receipt_path, receipt)
    errors: list[str] = []
    try:
        for op in operations:
            _require_cfg_path(cfg, root, op["path"])
            _require_cfg_path(cfg, root, op["source"])
            entry = next(e for e in entries if e.path == op["source"])
            _revalidate_entry(root, staging_dir, entry)
            receipt["attempted"].append(op["path"])
            _write_local_receipt(receipt_path, receipt)
            _run_recorded_mutation(root, _validate_rel_path(op["path"]),
                                   _unpack_image(op["before"]), _unpack_image(op["after"]),
                                   receipt_path, receipt, op)
            (conflict_copies if op["conflict"] else applied).append(op["path"])
        # A later operation/receipt fsync can interleave with edits to an earlier
        # path. Do not report complete based only on per-operation checks.
        for op in operations:
            try:
                _verify_operation_evidence(root, op)
            except (OSError, TransportError):
                op["state"] = "uncertain"
                _write_local_receipt(receipt_path, receipt)
                raise
    except (OSError, TransportError) as exc:
        # Receipt covers the whole planned set, including an uncertain last write.
        # Return explicit partial so callers retain the rollback handle.
        errors.append(type(exc).__name__ + ": apply interrupted; inspect receipt and rollback")
    return ApplyResult(
        staging_id, tuple(applied), tuple(conflict_copies), tuple(skipped),
        journal_dir.name, tuple(conflicts), "partial" if errors else "complete", tuple(errors),
    )


def _revalidate_entry(root: Path, staging: Path, entry: FileDiffEntry):
    rel = _validate_rel_path(entry.path)
    local, remote = _local_image(root, rel), _local_image(staging, rel)
    if (_image_hash(local[0]), _image_hash(remote[0])) != (entry.local_sha256, entry.remote_sha256):
        raise TransportError("local or downloaded file changed since diff")
    if (entry.local_mode is not None and local[1] != entry.local_mode) or (
        entry.remote_mode is not None and remote[1] != entry.remote_mode
    ):
        raise TransportError("local or downloaded mode changed since diff")
    return local, remote


def _pack_image(image: tuple[bytes | None, int | None]) -> dict[str, Any]:
    data, mode = image
    return {"data": base64.b64encode(data).decode("ascii") if data is not None else None,
            "mode": mode, "sha256": _image_hash(data)}


def _unpack_image(image: Mapping[str, Any]) -> tuple[bytes | None, int | None]:
    data = base64.b64decode(image["data"], validate=True) if image["data"] is not None else None
    mode = image["mode"]
    if _image_hash(data) != image["sha256"] or (
        data is None and mode is not None
    ) or (data is not None and (type(mode) is not int or not 0 <= mode <= 0o7777)):
        raise TransportError("corrupted rollback image")
    return data, mode


def _local_journal_dir(root: Path) -> Path:
    parent = _staging_base(root) / "rollbacks"
    # Validate existing components using the existing root validator.
    _root(str(parent.parent))
    parent.mkdir(mode=0o700, exist_ok=True)
    _root(str(parent))
    directory = Path(tempfile.mkdtemp(prefix="apply-", dir=parent))
    # Persist the handle's directory entry before recording a mutation intent.
    for path in (parent, parent.parent, root):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return directory


def _write_local_receipt(path: Path, receipt: Mapping[str, Any]) -> None:
    fd, temp = tempfile.mkstemp(prefix="receipt-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(receipt, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


_mutation_record: ContextVar[Any] = ContextVar("sync_mutation_record", default=None)


def _require_atomic_rename():
    if sys.platform != "linux":
        raise TransportError("safe local apply requires Linux renameat2")
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        raise TransportError("safe local apply requires renameat2")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    return rename


def _atomic_rename(src_fd: int, src: str, dst_fd: int, dst: str, flags: int) -> None:
    rename = _require_atomic_rename()
    if rename(src_fd, os.fsencode(src), dst_fd, os.fsencode(dst), flags) != 0:
        error = ctypes.get_errno()
        raise OSError(error, "atomic sync rename failed")


def _probe_atomic_rename(root: Path) -> None:
    """Check kernel availability without creating or renaming any path."""
    rename = _require_atomic_rename()
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for flags in (1, 2):
            if rename(fd, b"", fd, b"", flags) == 0:
                raise TransportError("unexpected atomic sync capability probe result")
            if ctypes.get_errno() != errno.ENOENT:
                raise TransportError("atomic sync primitives are unavailable")
    finally:
        os.close(fd)


def _identity(fd: int) -> list[int]:
    info = os.fstat(fd)
    return [info.st_dev, info.st_ino]


def _open_lineage(root: Path, rel: Path, *, create: bool = False) -> list[int]:
    fds = [os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)]
    try:
        for part in rel.parts[:-1]:
            if create:
                try:
                    os.mkdir(part, dir_fd=fds[-1])
                    os.fsync(fds[-1])
                except FileExistsError:
                    pass
            fds.append(os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fds[-1]))
        return fds
    except BaseException:
        for fd in reversed(fds):
            os.close(fd)
        raise


def _check_lineage(root: Path, rel: Path, expected) -> None:
    current = _open_lineage(root, rel)
    try:
        if [_identity(fd) for fd in current] != expected:
            raise TransportError("workspace parent lineage changed; manual recovery required")
    finally:
        for fd in reversed(current):
            os.close(fd)


def _run_recorded_mutation(root, rel, before, after, path, receipt, evidence) -> None:
    token = _mutation_record.set((path, receipt, evidence))
    try:
        _replace_local_image(root, rel, before, after)
    finally:
        _mutation_record.reset(token)


def _verify_operation_evidence(root: Path, op) -> None:
    rel = _validate_rel_path(op["path"])
    _check_lineage(root, rel, op["lineage"])
    fds = _open_lineage(root, rel)
    try:
        if [_identity(fd) for fd in fds] != op["lineage"]:
            raise TransportError("operation lineage changed")
        if _image_at(fds[-1], rel.name) != _unpack_image(op["after"]):
            raise TransportError("operation postimage changed")
        if _image_at(fds[-1], _quarantine_path(rel, op).name) != _unpack_image(op["before"]):
            raise TransportError("retained displaced image changed; manual recovery required")
        for name, image, key in ((rel.name, op["after"], "installed_inode"),
                                 (_quarantine_path(rel, op).name, op["before"], "displaced_inode")):
            expected = op.get(key)
            if image["data"] is not None:
                if expected is None:
                    raise TransportError("operation lacks durable inode evidence")
                info = os.stat(name, dir_fd=fds[-1], follow_symlinks=False)
                if [info.st_dev, info.st_ino] != expected:
                    raise TransportError("operation inode evidence changed")
            elif key == "installed_inode" and (key not in op or expected is not None):
                raise TransportError("operation lacks durable absence evidence")
        _check_lineage(root, rel, op["lineage"])
    finally:
        for fd in reversed(fds):
            os.close(fd)


def _quarantine_path(rel: Path, evidence) -> Path:
    path = Path(evidence["quarantine"])
    if path.parent != rel.parent or not re.fullmatch(r"\.harness-apply-[0-9a-f]{24}", path.name):
        raise TransportError("corrupted quarantine path")
    return path


def _replace_local_image(root: Path, rel: Path, before, after) -> None:
    """Retain the *actual* displaced inode, never blindly exchange it back.

    The durable intent names the sibling quarantine before any mutation. Even
    validated displaced inodes remain: an already-open writer may still use one.
    Lineage is checked before and after, but this is not a filesystem transaction
    against arbitrary concurrent directory renames or already-open in-place I/O.
    A parent moved after the last check can receive the rename outside the current
    workspace path. Post-check divergence is partial/manual recovery, never a
    successful rollback; the actual displaced inode stays in that moved parent's
    named quarantine and the planned images remain in the receipt. These checks
    detect divergence, not absolute containment against hostile directory moves.
    """
    _require_atomic_rename()
    record = _mutation_record.get()
    if record is None:
        raise TransportError("local mutation requires a durable recovery receipt")
    receipt_path, receipt, evidence = record
    fds = _open_lineage(root, rel, create=after[0] is not None)
    parent = fds[-1]
    temp = f".harness-apply-{os.urandom(12).hex()}"
    created = False
    started = False
    evidence.update(quarantine=rel.with_name(temp).as_posix(),
                    lineage=[_identity(fd) for fd in fds], state="prepared")
    try:
        _write_local_receipt(receipt_path, receipt)
        if "input_lineage" in evidence and evidence["lineage"] != evidence["input_lineage"]:
            raise TransportError("rollback parent lineage changed before mutation")
        if _image_at(parent, rel.name) != before:
            raise TransportError("destination changed before mutation")
        data, mode = after
        installed = None
        if data is not None:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
            created = True
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                os.fchmod(stream.fileno(), mode)
                stream.flush()
                os.fsync(stream.fileno())
                installed = _identity(stream.fileno())
        _check_lineage(root, rel, evidence["lineage"])
        if _image_at(parent, rel.name) != before:
            raise TransportError("destination changed during mutation preparation")
        if before[0] is not None:
            info = os.stat(rel.name, dir_fd=parent, follow_symlinks=False)
            evidence["expected_displaced_inode"] = [info.st_dev, info.st_ino]
        if "input_inode" in evidence and evidence.get("expected_displaced_inode") != evidence["input_inode"]:
            raise TransportError("rollback postimage inode changed before mutation")
        evidence["installed_inode"] = installed
        evidence["state"] = "mutating"
        _write_local_receipt(receipt_path, receipt)
        # The final check cannot close a writer race. Exchange/quarantine captures
        # what was actually there at the syscall, and NOREPLACE protects additions.
        _check_lineage(root, rel, evidence["lineage"])
        started = True
        if data is None:
            _atomic_rename(parent, rel.name, parent, temp, 1)  # RENAME_NOREPLACE
        else:
            _atomic_rename(parent, temp, parent, rel.name, 1 if before[0] is None else 2)
        os.fsync(parent)
        _check_lineage(root, rel, evidence["lineage"])
        displaced = _image_at(parent, temp)
        evidence["displaced"] = _pack_image(displaced)
        if before[0] is not None:
            info = os.stat(temp, dir_fd=parent, follow_symlinks=False)
            evidence["displaced_inode"] = [info.st_dev, info.st_ino]
            if evidence["displaced_inode"] != evidence["expected_displaced_inode"]:
                raise TransportError("displaced inode differs; retained quarantine needs manual recovery")
        if displaced != before:
            raise TransportError("displaced image differs; retained quarantine needs manual recovery")
        if _image_at(parent, rel.name) != after:
            raise TransportError("destination changed after mutation")
        if installed is not None:
            info = os.stat(rel.name, dir_fd=parent, follow_symlinks=False)
            if [info.st_dev, info.st_ino] != installed:
                raise TransportError("installed inode changed after mutation")
        _check_lineage(root, rel, evidence["lineage"])
        evidence["state"] = "complete"
        _write_local_receipt(receipt_path, receipt)
    except (OSError, TransportError):
        evidence["state"] = "uncertain" if started else "blocked"
        _write_local_receipt(receipt_path, receipt)
        raise
    finally:
        # Never unlink a potentially displaced inode, including after success.
        if created and not started:
            os.unlink(temp, dir_fd=parent)
        for fd in reversed(fds):
            os.close(fd)


def _validate_rollback_operations(receipt):
    """Validate the entire receipt before any restore, including nested evidence.

    Version 1 receipts are not migrated: absent ownership evidence never grants
    permission to mutate. Structural corruption rejects the whole selected set.
    """
    def identity(value):
        return (isinstance(value, list) and len(value) == 2
                and all(type(part) is int and part >= 0 for part in value))

    def evidence(value, rel):
        if not isinstance(value, dict):
            raise TransportError("corrupted rollback evidence")
        state = value.get("state")
        if state is not None and (not isinstance(state, str) or state not in {
            "prepared", "mutating", "complete", "uncertain", "blocked",
        }):
            raise TransportError("corrupted rollback state")
        if state is not None or "lineage" in value or "quarantine" in value:
            lineage = value.get("lineage")
            if (not isinstance(lineage, list) or len(lineage) != len(rel.parts)
                    or not all(identity(item) for item in lineage)
                    or not isinstance(value.get("quarantine"), str)):
                raise TransportError("corrupted rollback lineage/quarantine")
            _quarantine_path(rel, value)
        for key in ("installed_inode", "displaced_inode", "expected_displaced_inode", "input_inode"):
            if key in value and value[key] is not None and not identity(value[key]):
                raise TransportError("corrupted rollback inode evidence")
        if "input_lineage" in value and (
            not isinstance(value["input_lineage"], list)
            or len(value["input_lineage"]) != len(rel.parts)
            or not all(identity(item) for item in value["input_lineage"])
        ):
            raise TransportError("corrupted rollback input lineage")
        if "displaced" in value:
            _unpack_image(value["displaced"])

    if (not isinstance(receipt, dict) or type(receipt.get("rolled_back")) is not bool
            or not isinstance(receipt.get("operations"), list)):
        raise TransportError("corrupted rollback receipt")
    operations = []
    paths = set()
    for op in receipt["operations"]:
        if (not isinstance(op, dict) or not isinstance(op.get("path"), str)
                or not isinstance(op.get("source"), str)):
            raise TransportError("corrupted rollback operation path/source")
        rel = _validate_rel_path(op["path"])
        _validate_rel_path(op["source"])
        if op["path"] in paths:
            raise TransportError("duplicate rollback operation")
        paths.add(op["path"])
        before, after = _unpack_image(op["before"]), _unpack_image(op["after"])
        evidence(op, rel)
        if "recovery" in op:
            evidence(op["recovery"], rel)
        operations.append((op, rel, before, after))
    for key in ("attempted", "restored"):
        values = receipt.get(key)
        if (not isinstance(values, list) or not all(isinstance(item, str) for item in values)
                or len(values) != len(set(values)) or set(values) - paths):
            raise TransportError("corrupted rollback progress")
    return operations


def rollback_local_diff(
    cfg: Config, *, owner_id: str, staging_id: str, rollback_id: str,
) -> ApplyResult:
    """Restore only proven completed mutations with matching postimage ownership.

    Bytes/mode alone are not ownership: installed device/inode and retained
    displaced evidence must match. Prepared/uncertain operations and legacy
    receipts lacking identity fail closed, without inferring or migrating proof.
    A verified completed recovery is a no-op; divergent work remains partial.
    This operation has no server-side effects. See _replace_local_image for the
    bounded directory-rename containment limitation.
    """
    try:
        preview = offline_upload_preview(cfg, owner_id=owner_id, staging_id=staging_id)
        root = Path(preview.source)
        label(rollback_id, "rollback_id")
        directory = _root(str(_staging_base(root) / "rollbacks" / rollback_id))
        raw, _ = _local_image(directory, Path("receipt.json"))
        receipt = json.loads(raw or b"")
        if (receipt["version"], receipt["staging_id"], receipt["workspace_root"]) != (1, staging_id, str(root)):
            raise TransportError("rollback receipt does not match workspace/staging")
        operations = _validate_rollback_operations(receipt)
    except (OSError, ValueError, KeyError, TypeError, PreviewError) as exc:
        raise TransportError("rollback receipt is unavailable or corrupted") from exc
    from dontdo.guards.space import require_free_space

    _probe_atomic_rename(root)
    require_free_space(root, need_bytes=sum(len(before[0] or b"") for _, _, before, _ in operations)
                       + len(raw or b"") * 2, need_inodes=len(operations) + 2)
    restored: list[str] = []
    skipped: list[str] = []
    conflicts: list[str] = []
    completed = set(receipt.get("restored", []))
    for op, rel, before, after in reversed(operations):
        try:
            _require_cfg_path(cfg, root, op["path"])
            _require_cfg_path(cfg, root, op.get("source", op["path"]))
            if op.get("state") != "complete":
                # A plan/attempt is not proof of a write. Untouched plans may be
                # acknowledged only as no-ops, never used to undo a postimage.
                if op.get("state") is None and not op.get("recovery") and _local_image(root, rel) == before:
                    skipped.append(op["path"])
                    continue
                raise TransportError("apply lacks completed ownership evidence; manual recovery required")
            recovery = op.get("recovery")
            if recovery is not None:
                if recovery.get("state") != "complete":
                    raise TransportError("rollback evidence requires manual recovery")
                _verify_operation_evidence(root, dict(
                    recovery, path=op["path"], before=op["after"], after=op["before"],
                ))
                skipped.append(op["path"])
            else:
                if receipt["rolled_back"] or op["path"] in completed or op["path"] not in receipt["attempted"]:
                    raise TransportError("rollback progress lacks completed recovery evidence")
                _verify_operation_evidence(root, op)
                recovery = op["recovery"] = {
                    "input_inode": op["installed_inode"], "input_lineage": op["lineage"],
                }
                _run_recorded_mutation(root, rel, after, before,
                                       directory / "receipt.json", receipt, recovery)
                restored.append(op["path"])
            completed.add(op["path"])
            receipt["restored"] = sorted(completed)
            _write_local_receipt(directory / "receipt.json", receipt)
        except (OSError, TransportError):
            conflicts.append(op["path"])
    if not conflicts:
        for op, rel, before, _after in operations:
            try:
                _require_cfg_path(cfg, root, op["path"])
                if "lineage" in op:
                    _check_lineage(root, rel, op["lineage"])
                if _local_image(root, rel) != before:
                    raise TransportError("rollback postimage changed")
                if op.get("recovery", {}).get("state") == "complete":
                    _verify_operation_evidence(root, dict(
                        op["recovery"], path=op["path"],
                        before=op["after"], after=op["before"],
                    ))
            except (OSError, TransportError):
                conflicts.append(op["path"])
    if not conflicts:
        receipt["rolled_back"] = True
        _write_local_receipt(directory / "receipt.json", receipt)
    return ApplyResult(staging_id, tuple(restored), (), tuple(skipped), rollback_id,
                       tuple(conflicts), "partial" if conflicts else "rolled_back")
