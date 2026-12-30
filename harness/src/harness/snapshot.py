"""Cycle snapshot & manifest (SAF-01, D1-D3).

Captures a pre-write manifest and content blobs of the live workspace, excluding secrets,
VCS directories, build caches, symlinks, hardlinks, and `.gitignore` entries.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .atomic_write import (
    _open_dir_chain,
    atomic_write_bytes,
    atomic_write_text,
    file_identity,
    safe_append_private_line,
    safe_open_read_bytes,
    safe_read_optional_metadata_bytes,
    safe_unlink,
)
from .port import ToolError
from .secret_paths import is_secret_path, is_vcs_or_config_path
from .shadow_git import (
    DEFAULT_ORPHAN_REF_RETENTION_S,
    SHADOW_MODES,
    SHADOW_REF_PREFIX,
    PruneOrphanRefsResult,
    ShadowGitStore,
    ShadowSnapshotRef,
    prune_orphan_refs,
    sanitize_git_env,
)

MAX_SNAPSHOT_BYTES = 512 * 1024 * 1024  # D2: 512 MiB
MAX_SNAPSHOT_FILES = 5000               # D2: 5000 files
MAX_BINARY_SNAPSHOT_BYTES = 10 * 1024 * 1024  # H08-S05-10: configurable binary rollback limit
RETENTION_MAX_CYCLES = 5                # D3: keep 5 most recent cycles
RETENTION_MAX_AGE_S = 7 * 86400         # D3: or 7 days

# H08-S07-03: forced on all internal git invocations so untrusted .git/config cannot run
# external fsmonitor hooks or mangle non-ASCII paths.
SAFE_GIT_FLAGS: tuple[str, ...] = ("-c", "core.fsmonitor=false", "-c", "core.quotePath=false")


class SandboxGuaranteeError(ToolError):
    """Raised when OS sandbox or byte-for-byte rollback cannot be guaranteed (refuse, never downgrade)."""


def build_safe_git_command(args: Sequence[str], *, git_bin: str = "git") -> list[str]:
    """Build an internal git command forcing `-c core.fsmonitor=false -c core.quotePath=false` (H08-S07-03)."""
    cleaned = [str(a) for a in args]
    if cleaned and os.path.basename(cleaned[0]) == "git":
        git_bin = cleaned[0]
        cleaned = cleaned[1:]
    return [git_bin, *SAFE_GIT_FLAGS, *cleaned]


def run_safe_git(
    args: Sequence[str],
    *,
    cwd: Path | str,
    timeout: float = 30.0,
    runner: Callable[..., Any] = subprocess.run,
    check: bool = False,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run an internal git command with forced fsmonitor/quotePath safety flags (H08-S07-03)."""
    cmd = build_safe_git_command(args)
    run_env = dict(os.environ if env is None else env)
    run_env.setdefault("GIT_TERMINAL_PROMPT", "0")
    return runner(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
        env=run_env,
    )


def is_binary_bytes(data: bytes, *, sample_size: int = 8192) -> bool:
    """Return True if `data` appears to be binary (NUL byte or invalid UTF-8 in sample)."""
    if not data:
        return False
    sample = data[:sample_size]
    if b"\x00" in sample:
        return True
    try:
        sample.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


def assert_metadata_outside_workspace(metadata_dir: Path, workspace: Path) -> None:
    """Fail closed if rollback/snapshot metadata lives inside the working tree (H08-S05-10)."""
    ws = Path(workspace).resolve(strict=True)
    meta = Path(os.path.abspath(metadata_dir))
    if meta.resolve() != meta:
        raise ToolError("rollback metadata directory must not contain symlinks")
    if meta.is_relative_to(ws):
        raise ToolError("rollback metadata must be stored outside the working tree")


def ensure_private_metadata_perms(path: Path) -> None:
    """Ensure rollback metadata file has `0600` (or dir `0700`) permissions (H08-S05-10)."""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise ToolError("rollback metadata path must not be a symlink")
    expected = 0o700 if stat.S_ISDIR(st.st_mode) else 0o600
    if (stat.S_IMODE(st.st_mode) & 0o777) != expected:
        os.chmod(path, expected)


def enforce_sandbox_guarantee(
    *,
    sandbox_available: bool,
    rollback_guaranteed: bool = True,
    require_sandbox: bool = True,
    reason: str = "",
) -> None:
    """Enforce `refuse, never downgrade` semantics for OS sandbox & rollback guarantees (H08-S05-10)."""
    detail = f": {reason}" if reason else ""
    if require_sandbox and not sandbox_available:
        raise SandboxGuaranteeError(
            f"refusing execution: OS sandbox isolation is unavailable and cannot be downgraded{detail}"
        )
    if not rollback_guaranteed:
        raise SandboxGuaranteeError(
            f"refusing execution: byte-for-byte rollback cannot be guaranteed and cannot be downgraded{detail}"
        )


def check_os_sandbox_or_refuse(
    probe: Callable[[], bool] | None = None,
    *,
    rollback_guaranteed: bool = True,
    require_sandbox: bool = True,
) -> None:
    """Run an OS sandbox availability probe and fail closed (never downgrade) on failure."""
    available = True
    reason = ""
    if probe is not None:
        try:
            available = bool(probe())
            if not available:
                reason = "sandbox probe returned unavailable"
        except Exception as exc:  # noqa: BLE001
            available = False
            reason = str(exc) or type(exc).__name__
    enforce_sandbox_guarantee(
        sandbox_available=available,
        rollback_guaranteed=rollback_guaranteed,
        require_sandbox=require_sandbox,
        reason=reason,
    )


def validate_snapshot_target(
    workspace: Path,
    rel_path: str,
    *,
    max_binary_bytes: int = MAX_BINARY_SNAPSHOT_BYTES,
) -> tuple[bytes, str, os.stat_result]:
    """Fail-closed validation for snapshotting a single workspace target (H08-S05-10).

    Refuses symlinks (anywhere in path), directories, non-regular files, and binary
    files exceeding `max_binary_bytes` that cannot be rolled back byte-for-byte.
    """
    ws = Path(workspace).resolve(strict=True)
    rel = Path(rel_path)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise ToolError(f"invalid snapshot target path: {rel_path}")
    cur = ws
    for part in rel.parts:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError as exc:
            raise ToolError(f"snapshot target does not exist: {rel_path}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise ToolError(f"refusing to snapshot symlink: {rel_path}")
    if stat.S_ISDIR(st.st_mode):
        raise ToolError(f"refusing to snapshot directory: {rel_path}")
    if not stat.S_ISREG(st.st_mode):
        raise ToolError(f"refusing to snapshot non-regular file: {rel_path}")
    raw, digest, real_st = safe_open_read_bytes(ws, rel_path, max_bytes=MAX_SNAPSHOT_BYTES)
    if is_binary_bytes(raw) and len(raw) > max_binary_bytes:
        raise ToolError(
            f"refusing to snapshot binary file exceeding rollback size limit ({len(raw)} > {max_binary_bytes}): {rel_path}"
        )
    return raw, digest, real_st

_EXCLUDED_CACHE_DIRS = frozenset({
    "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "dist", "build", "target", ".next",
})


@dataclass(frozen=True)
class SnapshotFileEntry:
    path: str
    sha256: str
    size: int
    mode: int
    blob: str


@dataclass(frozen=True)
class ExcludedEntry:
    path: str
    reason: str


@dataclass(frozen=True)
class SnapshotManifest:
    schema_version: int
    cycle_id: str
    created_at: float
    complete: bool
    total_bytes: int
    files: tuple[SnapshotFileEntry, ...]
    excluded: tuple[ExcludedEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "cycle_id": self.cycle_id,
            "created_at": self.created_at,
            "complete": self.complete,
            "total_bytes": self.total_bytes,
            "files": [asdict(f) for f in self.files],
            "excluded": [asdict(e) for e in self.excluded],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SnapshotManifest:
        if not isinstance(data, dict) or data.get("schema_version") != 1 or not isinstance(data.get("files"), list):
            raise ToolError("unsupported snapshot manifest schema")
        return cls(
            schema_version=1,
            cycle_id=str(data["cycle_id"]),
            created_at=float(data["created_at"]),
            complete=bool(data["complete"]),
            total_bytes=int(data["total_bytes"]),
            files=tuple(SnapshotFileEntry(**f) for f in data["files"]),
            excluded=tuple(ExcludedEntry(**e) for e in data.get("excluded", [])),
        )


def load_snapshot_blob(cycle_dir: Path, entry: SnapshotFileEntry) -> bytes:
    """Restore only the content-addressed, individually verified baseline bytes."""
    if (not isinstance(entry.sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", entry.sha256)
            or entry.blob != f"{entry.sha256}.blob" or type(entry.size) is not int
            or not 0 <= entry.size <= MAX_SNAPSHOT_BYTES):
        raise ToolError("invalid snapshot blob metadata")
    raw, digest, _ = safe_open_read_bytes(cycle_dir, f"blobs/{entry.blob}", max_bytes=entry.size)
    if len(raw) != entry.size or digest != entry.sha256:
        raise ToolError("snapshot blob integrity mismatch")
    return raw


def _load_gitignore_patterns(workspace: Path) -> list[str]:
    gi = workspace / ".gitignore"
    try:
        st = os.lstat(gi)
    except OSError:
        return []
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return []
    patterns: list[str] = []
    for line in gi.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("!"):
            continue
        patterns.append(s.rstrip("/"))
    return patterns


def _matches_gitignore(rel_path: str, patterns: list[str]) -> bool:
    if not patterns:
        return False
    parts = rel_path.split("/")
    for pat in patterns:
        if fnmatch.fnmatch(rel_path, pat) or any(fnmatch.fnmatch(p, pat) for p in parts):
            return True
    return False


def _exclusion_roots(exclude_paths: tuple[Path, ...]) -> tuple[str, ...]:
    roots: list[str] = []
    for path in exclude_paths:
        try:
            roots.append(os.path.realpath(path))
        except OSError:
            continue
    return tuple(roots)


def _is_excluded_real(real: str, roots: tuple[str, ...]) -> bool:
    return any(real == root or real.startswith(root + os.sep) for root in roots)


def _iter_workspace_files(
    ws: Path, *, exclude_paths: tuple[Path, ...] = ()
):
    """Yield tracked (`"file"`) and skipped (`"excluded"`) workspace entries.

    The filter order is the snapshot contract: secrets/VCS, cache dirs, symlinks,
    hardlinks, cross-device entries and `.gitignore` matches never reach a manifest.
    """
    gi_patterns = _load_gitignore_patterns(ws)
    root_dev = os.lstat(ws).st_dev
    excluded_roots = _exclusion_roots(exclude_paths)

    for cur_root, dirs, names in os.walk(ws, followlinks=False):
        cur_path = Path(cur_root)
        rel_dir = cur_path.relative_to(ws)
        kept_dirs: list[str] = []
        for d in sorted(dirs):
            rel_sub = (rel_dir / d).as_posix() if str(rel_dir) != "." else d
            sub_path = cur_path / d
            try:
                dst = os.lstat(sub_path)
            except OSError:
                yield "excluded", rel_sub, "stat_error"
                continue
            if stat.S_ISLNK(dst.st_mode):
                yield "excluded", rel_sub, "symlink"
                continue
            if dst.st_dev != root_dev:
                yield "excluded", rel_sub, "cross_device"
                continue
            if d in _EXCLUDED_CACHE_DIRS:
                yield "excluded", rel_sub, "cache_or_deps"
                continue
            if is_vcs_or_config_path(rel_sub) or is_secret_path(rel_sub):
                yield "excluded", rel_sub, "secret_or_vcs"
                continue
            if _matches_gitignore(rel_sub, gi_patterns):
                yield "excluded", rel_sub, "gitignore"
                continue
            if _is_excluded_real(os.path.realpath(sub_path), excluded_roots):
                yield "excluded", rel_sub, "internal"
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        for name in sorted(names):
            rel_file = (rel_dir / name).as_posix() if str(rel_dir) != "." else name
            fpath = cur_path / name
            try:
                fst = os.lstat(fpath)
            except OSError:
                yield "excluded", rel_file, "stat_error"
                continue
            if stat.S_ISLNK(fst.st_mode):
                yield "excluded", rel_file, "symlink"
                continue
            if not stat.S_ISREG(fst.st_mode):
                yield "excluded", rel_file, "non_regular"
                continue
            if fst.st_dev != root_dev:
                yield "excluded", rel_file, "cross_device"
                continue
            if fst.st_nlink != 1:
                yield "excluded", rel_file, "hardlink"
                continue
            if is_secret_path(rel_file) or is_vcs_or_config_path(rel_file):
                yield "excluded", rel_file, "secret_or_vcs"
                continue
            if _matches_gitignore(rel_file, gi_patterns):
                yield "excluded", rel_file, "gitignore"
                continue
            if _is_excluded_real(os.path.realpath(fpath), excluded_roots):
                yield "excluded", rel_file, "internal"
                continue
            yield "file", rel_file, fst


def scan_workspace(
    workspace: Path,
    *,
    exclude_paths: tuple[Path, ...] = (),
    with_modes: bool = False,
) -> dict[str, str | tuple[str, int]]:
    """Return the digest, optionally with permissions, for each included workspace file."""
    ws = Path(workspace).resolve(strict=True)
    found: dict[str, str | tuple[str, int]] = {}
    for kind, rel, _ in _iter_workspace_files(ws, exclude_paths=exclude_paths):
        if kind != "file":
            continue
        _, digest, st = safe_open_read_bytes(ws, rel, max_bytes=MAX_SNAPSHOT_BYTES)
        found[rel] = (digest, stat.S_IMODE(st.st_mode) & 0o777) if with_modes else digest
    return found


def _publish_snapshot_change(
    workspace: Path,
    rel: str,
    before: SnapshotFileEntry | None,
    after: SnapshotFileEntry | None,
    source: Path,
) -> None:
    """Apply one change, checking the same preimage on forward and compensating writes."""
    identity = None
    if before is not None:
        _, digest, st = safe_open_read_bytes(workspace, rel, max_bytes=MAX_SNAPSHOT_BYTES)
        if digest != before.sha256 or stat.S_IMODE(st.st_mode) & 0o777 != before.mode:
            raise ToolError(f"файл изменился во время отката: {rel}")
        identity = file_identity(st)
    if after is None:
        if before is None or not safe_unlink(workspace, rel, expected_sha256=before.sha256,
                                             expected_identity=identity):
            raise ToolError(f"не удалить {rel}: файл изменился во время отката")
        return
    if type(after.mode) is not int or not 0 <= after.mode <= 0o777:
        raise ToolError("invalid snapshot mode")
    atomic_write_bytes(
        Path(rel), load_snapshot_blob(source, after), workspace=workspace, mode=after.mode,
        expected_base_sha256=before.sha256 if before is not None else None,
        expected_identity=identity, expect_missing=before is None, create_parents=True,
    )


def restore_snapshot(
    workspace: Path,
    snapshot_dir: Path,
    target: SnapshotManifest,
    current: SnapshotManifest | None = None,
    *,
    current_dir: Path | None = None,
    commit: Callable[[], None] | None = None,
) -> tuple[list[str], list[str]]:
    """Restore changed files and publish the cursor, or compensate in reverse order.

    The caller verifies the full workspace first. Every write rechecks the file
    preimage so compensating for an error cannot silently override another edit.
    """
    ws = Path(workspace)
    source = Path(os.path.abspath(snapshot_dir))
    prior = current_dir or (source.with_name(current.cycle_id) if current else source)
    old = {entry.path: entry for entry in (current.files if current else ())}
    new = {entry.path: entry for entry in target.files}
    restored = [path for path, entry in new.items() if old.get(path) != entry]
    deleted = [path for path in old if path not in new]
    changes = restored + deleted
    # Verify both directions before changing any files. Keep only paths, not
    # another workspace-sized copy of the blobs, in memory.
    for path in changes:
        if path in new:
            load_snapshot_blob(source, new[path])
        if path in old:
            load_snapshot_blob(prior, old[path])
    applied: list[str] = []
    try:
        for path in changes:
            _publish_snapshot_change(ws, path, old.get(path), new.get(path), source)
            applied.append(path)
        if commit is not None:
            commit()
    except BaseException as exc:
        failed: list[str] = []
        for path in reversed(applied):
            try:
                _publish_snapshot_change(ws, path, new.get(path), old.get(path), prior)
            except (OSError, ValueError, ToolError):
                failed.append(path)
        if failed:
            raise ToolError(f"неполный откат: не удалось вернуть {len(failed)} файлов") from exc
        raise
    return restored, deleted


def ensure_harness_gitignored(workspace: Path) -> None:
    """Ensure `.harness/` is listed in `.gitignore` (only called in writable mode)."""
    gi = workspace / ".gitignore"
    try:
        st = os.lstat(gi)
        if stat.S_ISLNK(st.st_mode):
            return
        existing = gi.read_text(encoding="utf-8")
        lines = [line.strip() for line in existing.splitlines()]
        if ".harness/" in lines or ".harness" in lines:
            return
        sep = "" if (not existing or existing.endswith("\n")) else "\n"
        atomic_write_text(gi, f"{existing}{sep}.harness/\n", mode=0o644)
    except FileNotFoundError:
        atomic_write_text(gi, ".harness/\n", mode=0o644)


def _check_disk_space(target_dir: Path, required_bytes: int) -> None:
    fs = os.statvfs(target_dir)
    if fs.f_bavail * fs.f_frsize < required_bytes + 4 * 1024 * 1024 or (fs.f_files and not fs.f_favail):
        raise ToolError("ENOSPC: недостаточно свободного места для создания снимка")


def create_snapshot(
    workspace: Path,
    cycle_dir: Path,
    cycle_id: str,
    *,
    max_bytes: int = MAX_SNAPSHOT_BYTES,
    max_files: int = MAX_SNAPSHOT_FILES,
    max_binary_bytes: int | None = None,
    read_only: bool = False,
    require_outside_workspace: bool = False,
    sandbox_probe: Callable[[], bool] | None = None,
    update_gitignore: bool = True,
    exclude_paths: tuple[Path, ...] = (),
) -> SnapshotManifest:
    """Create a pre-write cycle snapshot manifest + blobs inside `cycle_dir`."""
    ws = Path(workspace).resolve(strict=True)
    cdir = Path(os.path.abspath(cycle_dir))
    if sandbox_probe is not None:
        check_os_sandbox_or_refuse(sandbox_probe, rollback_guaranteed=True, require_sandbox=True)
    if cdir.resolve() != cdir:
        raise ToolError("cycle directory must not contain symlinks")
    if (read_only or require_outside_workspace) and cdir.is_relative_to(ws):
        raise ToolError("rollback metadata / snapshot directory must be outside the workspace")
    if (cdir / "manifest.json").exists() or (cdir / "manifest.json").is_symlink():
        return load_snapshot_manifest(cdir, cycle_id=cycle_id)
    cdir.mkdir(parents=True, mode=0o700, exist_ok=True)
    ensure_private_metadata_perms(cdir)
    blobs_dir = cdir / "blobs"
    if blobs_dir.is_symlink():
        raise ToolError("cycle blob directory must not be a symlink")
    _check_disk_space(cdir, 0)
    if not read_only and update_gitignore:
        ensure_harness_gitignored(ws)
    blobs_dir.mkdir(mode=0o700, exist_ok=True)
    ensure_private_metadata_perms(blobs_dir)

    entries: list[SnapshotFileEntry] = []
    excluded: list[ExcludedEntry] = []
    total_bytes = 0

    for kind, rel, value in _iter_workspace_files(ws, exclude_paths=exclude_paths):
        if kind == "excluded":
            excluded.append(ExcludedEntry(rel, str(value)))
            continue
        fst = value

        if len(entries) >= max_files:
            raise ToolError(f"превышен лимит файлов снимка ({max_files})")
        if total_bytes + fst.st_size > max_bytes:
            raise ToolError(f"превышен лимит объёма снимка ({max_bytes} байт)")

        raw, digest, real_st = safe_open_read_bytes(ws, rel, max_bytes=max_bytes - total_bytes)
        if max_binary_bytes is not None and is_binary_bytes(raw) and len(raw) > max_binary_bytes:
            raise ToolError(
                f"refusing to snapshot binary file exceeding rollback size limit ({len(raw)} > {max_binary_bytes}): {rel}"
            )
        total_bytes += len(raw)
        entry = SnapshotFileEntry(rel, digest, len(raw), stat.S_IMODE(real_st.st_mode) & 0o777, f"{digest}.blob")
        blob_path = blobs_dir / entry.blob
        if blob_path.exists() or blob_path.is_symlink():
            load_snapshot_blob(cdir, entry)
        else:
            _check_disk_space(blobs_dir, len(raw))
            atomic_write_bytes(blob_path, raw, workspace=cdir, mode=0o600, expect_missing=True)
        entries.append(entry)

    manifest = SnapshotManifest(
        schema_version=1,
        cycle_id=cycle_id,
        created_at=time.time(),
        complete=len(excluded) == 0,
        total_bytes=total_bytes,
        files=tuple(entries),
        excluded=tuple(excluded),
    )
    payload = (json.dumps(manifest.to_dict(), ensure_ascii=False, indent=2) + "\n").encode()
    _check_disk_space(cdir, len(payload))
    atomic_write_bytes(cdir / "manifest.json", payload, workspace=cdir, mode=0o600, expect_missing=True)
    ensure_private_metadata_perms(cdir / "manifest.json")
    return manifest


def read_snapshot_metadata(cycle_dir: Path) -> dict[str, Any]:
    raw, _, _ = safe_open_read_bytes(Path(cycle_dir), "manifest.json", max_bytes=32 * 1024 * 1024)
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ToolError("invalid snapshot manifest")
    return data


def load_snapshot_manifest(cycle_dir: Path, *, cycle_id: str | None = None) -> SnapshotManifest:
    manifest = SnapshotManifest.from_dict(read_snapshot_metadata(cycle_dir))
    if cycle_id is not None and manifest.cycle_id != cycle_id:
        raise ToolError("snapshot cycle ID mismatch")
    return manifest


def prune_snapshots(
    cycles_root: Path,
    *,
    keep_count: int = RETENTION_MAX_CYCLES,
    max_age_s: float = RETENTION_MAX_AGE_S,
    now: float | None = None,
    active_cycle_id: str | None = None,
    preserve_evidence: bool = False,
) -> list[Path]:
    """Enforce retention; the runtime expires blob payloads without deleting reports."""
    root = Path(cycles_root)
    if not root.is_dir():
        return []
    now = time.time() if now is None else now
    dirs = [d for d in root.iterdir() if d.is_dir() and not d.is_symlink()]
    # Sort newest first by manifest created_at or directory mtime
    def _stamp(d: Path) -> float:
        mf = d / "manifest.json"
        if mf.is_file():
            try:
                return float(json.loads(mf.read_text(encoding="utf-8")).get("created_at", d.stat().st_mtime))
            except Exception:
                pass
        return d.stat().st_mtime

    dirs.sort(key=_stamp, reverse=True)
    removed: list[Path] = []
    for idx, d in enumerate(dirs):
        if active_cycle_id and d.name == active_cycle_id:
            continue
        age = now - _stamp(d)
        if idx >= keep_count or age > max_age_s:
            if not preserve_evidence:
                shutil.rmtree(d, ignore_errors=True)
            elif not _expire_blob_payloads(root, d):
                continue
            removed.append(d)
    return removed


def _expire_blob_payloads(root: Path, cycle_dir: Path) -> bool:
    try:
        manifest = load_snapshot_manifest(cycle_dir, cycle_id=cycle_dir.name)
    except (ToolError, OSError, ValueError, KeyError, TypeError):
        return False
    baseline = {entry.blob for entry in manifest.files}
    removed = False
    for directory in ("blobs", "versions"):
        parts = (cycle_dir.name, directory)
        try:
            fd, device = _open_dir_chain(root, parts)
        except ToolError:
            continue  # Missing or unsafe path; never follow it.
        try:
            for name in os.listdir(fd):
                if not re.fullmatch(r"[0-9a-f]{64}\.blob", name) or (directory == "blobs" and name not in baseline):
                    continue
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) and info.st_dev == device and info.st_nlink == 1:
                    removed |= safe_unlink(root, Path(*parts, name), expected_identity=file_identity(info))
        finally:
            os.close(fd)
    return removed


# ---- H08-S10-10: Private GIT_INDEX_FILE tree snapshots & <dead-end-note> ----

_GIT_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")
DEAD_END_NOTES_FILE = "dead_end_notes.jsonl"


@dataclass(frozen=True)
class GitTreeSnapshot:
    """CoW/tree snapshot captured via a temporary private `GIT_INDEX_FILE` (H08-S10-10)."""

    tree_sha: str
    workspace: str
    created_at: float
    head_sha: str | None = None
    include_untracked: bool = True
    index_file_mode: int = 0o600

    def to_dict(self) -> dict[str, Any]:
        return {
            "tree_sha": self.tree_sha,
            "workspace": self.workspace,
            "created_at": self.created_at,
            "head_sha": self.head_sha,
            "include_untracked": self.include_untracked,
            "index_file_mode": self.index_file_mode,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GitTreeSnapshot:
        tree_sha = str(data.get("tree_sha") or "")
        if not _GIT_SHA_RE.fullmatch(tree_sha):
            raise ToolError("invalid git tree snapshot sha")
        head_raw = data.get("head_sha")
        return cls(
            tree_sha=tree_sha,
            workspace=str(data.get("workspace") or ""),
            created_at=float(data.get("created_at") or 0.0),
            head_sha=str(head_raw) if head_raw is not None else None,
            include_untracked=bool(data.get("include_untracked", True)),
            index_file_mode=int(data.get("index_file_mode", 0o600)),
        )


def _make_private_git_index_dir(
    workspace: Path,
    temp_dir: Path | str | None = None,
) -> tuple[Path, Path]:
    """Create a private `0700` temp directory outside `.git` for a `0600` `GIT_INDEX_FILE`."""
    ws = workspace.resolve(strict=True)
    git_dir = ws / ".git"
    base_dir: str | None = None
    if temp_dir is not None:
        base = Path(os.path.abspath(temp_dir))
        if base.resolve() != base:
            raise ToolError("temporary index directory must not contain symlinks")
        if base.is_relative_to(git_dir):
            raise ToolError("private GIT_INDEX_FILE must be outside .git")
        base.mkdir(parents=True, mode=0o700, exist_ok=True)
        base_dir = str(base)
    priv_dir = Path(tempfile.mkdtemp(prefix="sqwidix-git-index-", dir=base_dir))
    os.chmod(priv_dir, 0o700)
    index_path = priv_dir / "index"
    if index_path.resolve(strict=False).is_relative_to(git_dir):
        shutil.rmtree(priv_dir, ignore_errors=True)
        raise ToolError("private GIT_INDEX_FILE must be outside .git")
    return priv_dir, index_path


def _harden_private_index_file(index_path: Path) -> None:
    if index_path.exists() and not index_path.is_symlink():
        os.chmod(index_path, 0o600)


def capture_git_tree_snapshot(
    workspace: Path | str,
    *,
    include_untracked: bool = True,
    temp_dir: Path | str | None = None,
    timeout: float = 30.0,
    runner: Callable[..., Any] = subprocess.run,
) -> GitTreeSnapshot:
    """Capture a working-tree Git tree object using a private `0600` `GIT_INDEX_FILE` (H08-S10-10).

    Never touches or mutates `.git/index` or the user's staged changes. Always forces
    `SAFE_GIT_FLAGS` (`core.fsmonitor=false`, `core.quotePath=false`).
    """
    ws = Path(workspace).resolve(strict=True)
    if not ws.is_dir():
        raise ToolError(f"snapshot workspace is not a directory: {workspace}")

    priv_dir, index_path = _make_private_git_index_dir(ws, temp_dir=temp_dir)
    try:
        env = dict(os.environ)
        env["GIT_INDEX_FILE"] = str(index_path)
        env["GIT_TERMINAL_PROMPT"] = "0"

        head_res = run_safe_git(
            ["rev-parse", "--verify", "HEAD"],
            cwd=ws,
            timeout=timeout,
            runner=runner,
            env=env,
        )
        head_sha = head_res.stdout.strip() if head_res.returncode == 0 else None
        if head_sha and not _GIT_SHA_RE.fullmatch(head_sha):
            head_sha = None

        if include_untracked:
            stage_res = run_safe_git(
                ["add", "-A", "--", "."],
                cwd=ws,
                timeout=timeout,
                runner=runner,
                env=env,
            )
            if stage_res.returncode != 0:
                detail = (stage_res.stderr or stage_res.stdout or "").strip()
                raise ToolError(f"git tree snapshot failed during add -A: {detail}")
        else:
            if head_sha is not None:
                rt_res = run_safe_git(
                    ["read-tree", head_sha],
                    cwd=ws,
                    timeout=timeout,
                    runner=runner,
                    env=env,
                )
                if rt_res.returncode != 0:
                    detail = (rt_res.stderr or rt_res.stdout or "").strip()
                    raise ToolError(f"git tree snapshot failed during read-tree: {detail}")
            stage_res = run_safe_git(
                ["add", "-u", "--", "."],
                cwd=ws,
                timeout=timeout,
                runner=runner,
                env=env,
            )
            if stage_res.returncode != 0:
                detail = (stage_res.stderr or stage_res.stdout or "").strip()
                raise ToolError(f"git tree snapshot failed during add -u: {detail}")

        _harden_private_index_file(index_path)

        tree_res = run_safe_git(
            ["write-tree"],
            cwd=ws,
            timeout=timeout,
            runner=runner,
            env=env,
        )
        if tree_res.returncode != 0:
            detail = (tree_res.stderr or tree_res.stdout or "").strip()
            raise ToolError(f"git tree snapshot failed during write-tree: {detail}")
        tree_sha = tree_res.stdout.strip()
        if not _GIT_SHA_RE.fullmatch(tree_sha):
            raise ToolError(f"invalid tree sha returned by write-tree: {tree_sha!r}")

        _harden_private_index_file(index_path)
        actual_mode = 0o600
        if index_path.exists() and not index_path.is_symlink():
            actual_mode = stat.S_IMODE(os.lstat(index_path).st_mode) & 0o777

        return GitTreeSnapshot(
            tree_sha=tree_sha,
            workspace=str(ws),
            created_at=time.time(),
            head_sha=head_sha,
            include_untracked=include_untracked,
            index_file_mode=actual_mode,
        )
    finally:
        try:
            if index_path.exists() or index_path.is_symlink():
                index_path.unlink()
        except OSError:
            pass
        shutil.rmtree(priv_dir, ignore_errors=True)


def restore_git_tree_snapshot(
    workspace: Path | str,
    tree_sha: str,
    *,
    clean_extra_files: bool = False,
    temp_dir: Path | str | None = None,
    timeout: float = 30.0,
    runner: Callable[..., Any] = subprocess.run,
) -> tuple[str, ...]:
    """Materialize a captured Git tree snapshot into `workspace` without touching `.git/index`.

    Returns the sorted tuple of file paths restored (and removed if `clean_extra_files=True`).
    """
    if not isinstance(tree_sha, str) or not _GIT_SHA_RE.fullmatch(tree_sha):
        raise ToolError(f"invalid git tree snapshot sha: {tree_sha!r}")
    ws = Path(workspace).resolve(strict=True)
    if not ws.is_dir():
        raise ToolError(f"restore workspace is not a directory: {workspace}")

    current_paths: set[str] = set()
    if clean_extra_files:
        cur_snap = capture_git_tree_snapshot(
            ws,
            include_untracked=True,
            temp_dir=temp_dir,
            timeout=timeout,
            runner=runner,
        )
        ls_cur = run_safe_git(
            ["ls-tree", "-r", "--name-only", cur_snap.tree_sha],
            cwd=ws,
            timeout=timeout,
            runner=runner,
        )
        if ls_cur.returncode == 0:
            current_paths = {line for line in ls_cur.stdout.splitlines() if line}

    priv_dir, index_path = _make_private_git_index_dir(ws, temp_dir=temp_dir)
    try:
        env = dict(os.environ)
        env["GIT_INDEX_FILE"] = str(index_path)
        env["GIT_TERMINAL_PROMPT"] = "0"

        rt_res = run_safe_git(
            ["read-tree", tree_sha],
            cwd=ws,
            timeout=timeout,
            runner=runner,
            env=env,
        )
        if rt_res.returncode != 0:
            detail = (rt_res.stderr or rt_res.stdout or "").strip()
            raise ToolError(f"git tree restore failed during read-tree: {detail}")
        _harden_private_index_file(index_path)

        co_res = run_safe_git(
            ["checkout-index", "-a", "-f"],
            cwd=ws,
            timeout=timeout,
            runner=runner,
            env=env,
        )
        if co_res.returncode != 0:
            detail = (co_res.stderr or co_res.stdout or "").strip()
            raise ToolError(f"git tree restore failed during checkout-index: {detail}")

        ls_target = run_safe_git(
            ["ls-tree", "-r", "--name-only", tree_sha],
            cwd=ws,
            timeout=timeout,
            runner=runner,
            env=env,
        )
        target_paths = {line for line in ls_target.stdout.splitlines() if line} if ls_target.returncode == 0 else set()

        touched = set(target_paths)
        if clean_extra_files:
            for rel in sorted(current_paths - target_paths):
                if is_vcs_or_config_path(rel):
                    continue
                try:
                    safe_unlink(ws, rel)
                    touched.add(rel)
                except (ToolError, OSError):
                    pass

        return tuple(sorted(touched))
    finally:
        try:
            if index_path.exists() or index_path.is_symlink():
                index_path.unlink()
        except OSError:
            pass
        shutil.rmtree(priv_dir, ignore_errors=True)


@dataclass(frozen=True)
class DeadEndNote:
    """Brief note saved when rewinding a dead-end hypothesis so the model does not repeat it (H08-S10-10)."""

    hypothesis: str
    failure_reason: str = ""
    target_ref: str = ""
    created_at: str = ""
    note_id: str = ""

    def format(self) -> str:
        return format_dead_end_note(self)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "dead_end_note",
            "note_id": self.note_id,
            "hypothesis": self.hypothesis,
            "failure_reason": self.failure_reason,
            "target_ref": self.target_ref,
            "created_at": self.created_at,
            "formatted": self.format(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DeadEndNote:
        hypothesis = str(data.get("hypothesis") or "").strip()
        if not hypothesis:
            raise ToolError("dead-end note requires a non-empty hypothesis")
        return cls(
            hypothesis=hypothesis,
            failure_reason=str(data.get("failure_reason") or "").strip(),
            target_ref=str(data.get("target_ref") or "").strip(),
            created_at=str(data.get("created_at") or "").strip(),
            note_id=str(data.get("note_id") or "").strip(),
        )


def _sanitize_dead_end_text(text: str) -> str:
    return text.replace("</dead-end-note>", "</dead-end-note_escaped>").strip()


def format_dead_end_note(
    note: DeadEndNote | str,
    *,
    failure_reason: str = "",
    target_ref: str = "",
) -> str:
    """Format a brief `<dead-end-note>` block for model context after rewinding a failed hypothesis."""
    if isinstance(note, DeadEndNote):
        hyp = _sanitize_dead_end_text(note.hypothesis)
        reason = _sanitize_dead_end_text(note.failure_reason or failure_reason)
        ref = _sanitize_dead_end_text(note.target_ref or target_ref).replace('"', "'")
    else:
        hyp = _sanitize_dead_end_text(str(note))
        reason = _sanitize_dead_end_text(failure_reason)
        ref = _sanitize_dead_end_text(target_ref).replace('"', "'")
    if not hyp:
        raise ValueError("dead-end note hypothesis must be non-empty")
    header = f'<dead-end-note target="{ref}">' if ref else "<dead-end-note>"
    lines = [header]
    if reason:
        lines.append(f"Tried: {hyp}")
        lines.append(f"Failed: {reason}")
    else:
        lines.append(hyp)
    lines.append("</dead-end-note>")
    return "\n".join(lines)


def record_dead_end_note(
    store_dir: Path | str,
    hypothesis: str,
    failure_reason: str = "",
    *,
    target_ref: str = "",
) -> DeadEndNote:
    """Persist a `<dead-end-note>` in append-only `dead_end_notes.jsonl` (`0600`) (H08-S10-10)."""
    hyp = str(hypothesis or "").strip()
    if not hyp:
        raise ValueError("dead-end note hypothesis must be non-empty")
    note = DeadEndNote(
        hypothesis=hyp,
        failure_reason=str(failure_reason or "").strip(),
        target_ref=str(target_ref or "").strip(),
        created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        note_id=f"den-{uuid.uuid4().hex[:12]}",
    )
    target_dir = Path(store_dir)
    try:
        info = os.lstat(target_dir)
    except FileNotFoundError:
        info = None
    except OSError as exc:
        raise ToolError(f"небезопасный каталог: {type(exc).__name__}") from exc
    if info is None:
        try:
            target_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        except FileExistsError:
            pass
        except OSError as exc:
            raise ToolError(f"небезопасный каталог: {type(exc).__name__}") from exc
    elif stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ToolError("небезопасный каталог")
    line = json.dumps(note.to_dict(), ensure_ascii=False) + "\n"
    safe_append_private_line(target_dir, DEAD_END_NOTES_FILE, line)
    return note


def read_dead_end_notes(store_dir: Path | str) -> list[DeadEndNote]:
    """Read all valid append-only `DeadEndNote` records from `store_dir/dead_end_notes.jsonl`."""
    raw_bytes = safe_read_optional_metadata_bytes(store_dir, DEAD_END_NOTES_FILE)
    if raw_bytes is None:
        return []
    raw = raw_bytes.decode("utf-8")
    notes: list[DeadEndNote] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, Mapping) or row.get("kind") != "dead_end_note":
            continue
        try:
            notes.append(DeadEndNote.from_dict(row))
        except ToolError:
            continue
    return notes


# ---- H08-S03-06: Consolidated shared shadow git snapshot helpers ------------


def capture_shadow_snapshot(
    workspace: Path | str,
    store_dir: Path | str,
    *,
    session_id: str,
    snapshot_id: str | None = None,
    mode: str = "simple",
    parent_commit: str | None = None,
    message: str | None = None,
    created_at: float | None = None,
    temp_dir: Path | str | None = None,
    base_env: Mapping[str, str] | None = None,
    timeout: float = 30.0,
    runner: Callable[..., Any] = subprocess.run,
) -> ShadowSnapshotRef:
    """Capture a `simple` or `advanced` workspace snapshot into the shared bare-ish shadow git store."""
    store = ShadowGitStore(store_dir)
    return store.capture_snapshot(
        workspace,
        session_id=session_id,
        snapshot_id=snapshot_id,
        mode=mode,
        parent_commit=parent_commit,
        message=message,
        created_at=created_at,
        temp_dir=temp_dir,
        base_env=base_env,
        timeout=timeout,
        runner=runner,
    )


def restore_shadow_snapshot(
    workspace: Path | str,
    store_dir: Path | str,
    ref_or_sha: ShadowSnapshotRef | str,
    *,
    clean_extra_files: bool = False,
    temp_dir: Path | str | None = None,
    base_env: Mapping[str, str] | None = None,
    timeout: float = 30.0,
    runner: Callable[..., Any] = subprocess.run,
) -> tuple[str, ...]:
    """Restore a workspace from a snapshot in the shared bare-ish shadow git store."""
    store = ShadowGitStore(store_dir)
    return store.restore_snapshot(
        workspace,
        ref_or_sha,
        clean_extra_files=clean_extra_files,
        temp_dir=temp_dir,
        base_env=base_env,
        timeout=timeout,
        runner=runner,
    )

@dataclass(frozen=True)
class ScopedShadowSnapshot:
    workspace: Path
    session_id: str
    paths: tuple[str, ...]
    ref: ShadowSnapshotRef


def capture_scoped_shadow_snapshot(
    workspace: Path, store_dir: Path, *, session_id: str, paths: Sequence[str],
) -> ScopedShadowSnapshot:
    """Explicit selected-file snapshot; never hand the live workspace to Git."""
    ws = workspace.resolve(strict=True)
    store = store_dir.resolve()
    rels = tuple(dict.fromkeys(paths))
    if not 1 <= len(rels) <= 128 or store.is_relative_to(ws):
        raise ToolError("shadow snapshot requires selected files and an external store")
    remaining = 16 * 1024 * 1024
    with tempfile.TemporaryDirectory(prefix="sqwidix-shadow-stage-") as temp:
        stage = Path(temp)
        for rel in rels:
            path = Path(rel)
            if (not path.parts or path.is_absolute() or ".." in path.parts or path.as_posix() != rel
                    or is_secret_path(rel) or is_vcs_or_config_path(rel)):
                raise ToolError("invalid or protected shadow snapshot path")
            data, _, st = safe_open_read_bytes(ws, rel, max_bytes=remaining)
            remaining -= len(data)
            atomic_write_bytes(stage / rel, data, workspace=stage, mode=0o700 if st.st_mode & 0o100 else 0o600,
                               expect_missing=True, create_parents=True)
        ref = capture_shadow_snapshot(stage, store, session_id=session_id)
    return ScopedShadowSnapshot(ws, session_id, rels, ref)
