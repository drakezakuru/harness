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
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from harness.atomic_write import _open_dir_chain, atomic_write_bytes, atomic_write_text, file_identity, safe_open_read_bytes, safe_unlink
from harness.port import ToolError
from harness.secret_paths import is_secret_path, is_vcs_or_config_path

MAX_SNAPSHOT_BYTES = 512 * 1024 * 1024  # D2: 512 MiB
MAX_SNAPSHOT_FILES = 5000               # D2: 5000 files
RETENTION_MAX_CYCLES = 5                # D3: keep 5 most recent cycles
RETENTION_MAX_AGE_S = 7 * 86400         # D3: or 7 days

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
    read_only: bool = False,
    update_gitignore: bool = True,
) -> SnapshotManifest:
    """Create a pre-write cycle snapshot manifest + blobs inside `cycle_dir`."""
    ws = Path(workspace).resolve(strict=True)
    cdir = Path(os.path.abspath(cycle_dir))
    if cdir.resolve() != cdir:
        raise ToolError("cycle directory must not contain symlinks")
    if read_only and cdir.is_relative_to(ws):
        raise ToolError("read-only cycle snapshot must be outside the workspace")
    if (cdir / "manifest.json").exists() or (cdir / "manifest.json").is_symlink():
        return load_snapshot_manifest(cdir, cycle_id=cycle_id)
    cdir.mkdir(parents=True, mode=0o700, exist_ok=True)
    blobs_dir = cdir / "blobs"
    if blobs_dir.is_symlink():
        raise ToolError("cycle blob directory must not be a symlink")
    _check_disk_space(cdir, 0)
    if not read_only and update_gitignore:
        ensure_harness_gitignored(ws)
    blobs_dir.mkdir(mode=0o700, exist_ok=True)

    gi_patterns = _load_gitignore_patterns(ws)
    root_dev = os.lstat(ws).st_dev

    entries: list[SnapshotFileEntry] = []
    excluded: list[ExcludedEntry] = []
    total_bytes = 0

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
                excluded.append(ExcludedEntry(rel_sub, "stat_error"))
                continue
            if stat.S_ISLNK(dst.st_mode):
                excluded.append(ExcludedEntry(rel_sub, "symlink"))
                continue
            if dst.st_dev != root_dev:
                excluded.append(ExcludedEntry(rel_sub, "cross_device"))
                continue
            if d in _EXCLUDED_CACHE_DIRS:
                excluded.append(ExcludedEntry(rel_sub, "cache_or_deps"))
                continue
            if is_vcs_or_config_path(rel_sub) or is_secret_path(rel_sub):
                excluded.append(ExcludedEntry(rel_sub, "secret_or_vcs"))
                continue
            if _matches_gitignore(rel_sub, gi_patterns):
                excluded.append(ExcludedEntry(rel_sub, "gitignore"))
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        for name in sorted(names):
            rel_file = (rel_dir / name).as_posix() if str(rel_dir) != "." else name
            fpath = cur_path / name
            try:
                fst = os.lstat(fpath)
            except OSError:
                excluded.append(ExcludedEntry(rel_file, "stat_error"))
                continue
            if stat.S_ISLNK(fst.st_mode):
                excluded.append(ExcludedEntry(rel_file, "symlink"))
                continue
            if not stat.S_ISREG(fst.st_mode):
                excluded.append(ExcludedEntry(rel_file, "non_regular"))
                continue
            if fst.st_dev != root_dev:
                excluded.append(ExcludedEntry(rel_file, "cross_device"))
                continue
            if fst.st_nlink != 1:
                excluded.append(ExcludedEntry(rel_file, "hardlink"))
                continue
            if is_secret_path(rel_file) or is_vcs_or_config_path(rel_file):
                excluded.append(ExcludedEntry(rel_file, "secret_or_vcs"))
                continue
            if _matches_gitignore(rel_file, gi_patterns):
                excluded.append(ExcludedEntry(rel_file, "gitignore"))
                continue

            if len(entries) >= max_files:
                raise ToolError(f"превышен лимит файлов снимка ({max_files})")
            if total_bytes + fst.st_size > max_bytes:
                raise ToolError(f"превышен лимит объёма снимка ({max_bytes} байт)")

            raw, digest, real_st = safe_open_read_bytes(ws, rel_file, max_bytes=max_bytes - total_bytes)
            total_bytes += len(raw)
            entry = SnapshotFileEntry(rel_file, digest, len(raw), stat.S_IMODE(real_st.st_mode) & 0o777, f"{digest}.blob")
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
