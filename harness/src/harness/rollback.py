"""Conflict-safe three-way diff and rollback for cycle edits (SAF-03)."""

from __future__ import annotations

import json
import os
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from harness.atomic_write import (
    ConflictError,
    WriteReceipt,
    atomic_write_bytes,
    safe_open_read_bytes,
    safe_unlink,
)
from harness.port import ToolError
from harness.secret_paths import is_secret_path, is_vcs_or_config_path
from harness.snapshot import (
    MAX_SNAPSHOT_BYTES,
    SnapshotFileEntry,
    SnapshotManifest,
    load_snapshot_blob,
)

RollbackStatus = Literal["safe", "unsafe", "ignored"]
Resolution = Literal["restore", "revert_agent", "keep_current"]
_SHA256 = re.compile(r"[a-f0-9]{64}")


@dataclass(frozen=True)
class RollbackItem:
    path: str
    status: RollbackStatus
    reason: str
    base_sha256: str | None
    expected_result_sha256: str | None
    current_sha256: str | None


@dataclass(frozen=True)
class RollbackResult:
    restored: tuple[str, ...]
    deleted: tuple[str, ...]
    kept: tuple[str, ...]
    conflicts: tuple[str, ...]
    ignored: tuple[str, ...]


@dataclass(frozen=True)
class JournalWrite:
    path: Path
    base_sha256: str | None
    result_sha256: str | None


@dataclass(frozen=True)
class JournalChanges:
    writes: tuple[JournalWrite, ...] = ()
    interrupted_paths: frozenset[str] = frozenset()


def validate_cycle_relpath(path: str) -> str:
    if (not isinstance(path, str) or path != unicodedata.normalize("NFKC", path)
            or any(ord(c) < 32 or c in "\\:" for c in path)
            or any(part in {"", ".", ".."} for part in path.split("/"))):
        raise ToolError("invalid cycle-relative path")
    return path


def _protected(path: str) -> bool:
    return is_secret_path(path) or is_vcs_or_config_path(path)


def read_cycle_changes(cycle_dir: Path) -> JournalChanges:
    """Read paired WriteJournal records; never infer a successful write from a before row."""
    try:
        raw, _, _ = safe_open_read_bytes(cycle_dir, "writes.jsonl", max_bytes=32 * 1024 * 1024)
    except ToolError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            return JournalChanges()
        raise
    before: dict[int, tuple[str, str | None]] = {}
    after: dict[int, str | None] = {}
    aborted: set[int] = set()
    for number, line in enumerate(raw.splitlines(), 1):
        try:
            record = json.loads(line)
            seq, phase = record["write_seq"], record["phase"]
            rel = validate_cycle_relpath(record["rel_path"])
            if type(seq) is not int or seq < 1 or phase not in {"before", "after", "aborted"}:
                raise ValueError
            if phase == "aborted":
                if seq not in before or before[seq][0] != rel or seq in after or seq in aborted:
                    raise ValueError
                aborted.add(seq)
                continue
            digest = record[f"{phase}_sha256"]
            if digest is not None and (not isinstance(digest, str) or not _SHA256.fullmatch(digest)):
                raise ValueError
            if phase == "before" and seq not in before:
                before[seq] = (rel, digest)
            elif phase == "after" and seq in before and before[seq][0] == rel and seq not in after and seq not in aborted:
                after[seq] = digest
            else:
                raise ValueError
        except (ValueError, KeyError, TypeError, ToolError) as exc:
            raise ToolError(f"invalid cycle write journal at line {number}") from exc
    return JournalChanges(
        tuple(JournalWrite(Path(before[seq][0]), before[seq][1], after[seq]) for seq in sorted(after)),
        frozenset(rel for seq, (rel, _) in before.items() if seq not in after and seq not in aborted),
    )


def _current_sha(workspace: Path, rel_path: str) -> str | None:
    try:
        _, digest, _ = safe_open_read_bytes(workspace, rel_path, max_bytes=MAX_SNAPSHOT_BYTES)
        return digest
    except ToolError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            return None
        raise


def _manifest_files(manifest: SnapshotManifest) -> dict[str, SnapshotFileEntry]:
    entries: dict[str, SnapshotFileEntry] = {}
    for entry in manifest.files:
        rel = validate_cycle_relpath(entry.path)
        if rel in entries or not isinstance(entry.sha256, str) or not _SHA256.fullmatch(entry.sha256):
            raise ToolError("invalid snapshot file metadata")
        entries[rel] = entry
    return entries


def preview_rollback(
    workspace: Path,
    manifest: SnapshotManifest,
    receipts: Sequence[WriteReceipt | JournalWrite],
    *,
    target_paths: set[str] | None = None,
    interrupted_paths: frozenset[str] = frozenset(),
) -> list[RollbackItem]:
    """Compare baseline, last verified cycle result, and current workspace bytes."""
    ws = Path(workspace)
    snap_by_path = _manifest_files(manifest)
    excluded = {entry.path: entry.reason for entry in manifest.excluded}
    first_base: dict[str, str | None] = {}
    last_result: dict[str, str | None] = {}
    chain_broken: set[str] = set()
    for rec in receipts:
        try:
            rel = validate_cycle_relpath((rec.path.relative_to(ws) if rec.path.is_absolute() else rec.path).as_posix())
        except ValueError as exc:
            raise ToolError("write journal path is outside the workspace") from exc
        if rel in last_result and last_result[rel] != rec.base_sha256:
            chain_broken.add(rel)
        first_base.setdefault(rel, rec.base_sha256)
        last_result[rel] = rec.result_sha256

    items: list[RollbackItem] = []
    for rel in dict.fromkeys([*first_base, *sorted(interrupted_paths)]):
        if target_paths is not None and rel not in target_paths:
            continue
        validate_cycle_relpath(rel)
        snap_entry = snap_by_path.get(rel)
        base = snap_entry.sha256 if snap_entry is not None else first_base.get(rel)
        result = last_result.get(rel)
        parts = rel.split("/")
        excluded_reason = next((excluded[prefix] for i in range(1, len(parts) + 1)
                                if (prefix := "/".join(parts[:i])) in excluded), None)
        if _protected(rel) or excluded_reason:
            items.append(RollbackItem(rel, "ignored", excluded_reason or "secret_or_vcs", base, result, None))
            continue
        try:
            current = _current_sha(ws, rel)
        except ToolError:
            items.append(RollbackItem(rel, "unsafe", "unreadable_current", base, result, None))
            continue
        if rel in interrupted_paths:
            reason = "interrupted_write"
        elif (snap_entry is None and base is not None) or (snap_entry is not None and first_base.get(rel) != base):
            reason = "baseline_mismatch"
        elif rel in chain_broken:
            reason = "discontinuous_journal"
        elif current == base:
            items.append(RollbackItem(rel, "safe", "already_at_base", base, result, current))
            continue
        elif current == result:
            items.append(RollbackItem(rel, "safe", "matches_cycle_result", base, result, current))
            continue
        else:
            reason = "modified_externally"
        items.append(RollbackItem(rel, "unsafe", reason, base, result, current))
    return items


def diff_cycle(
    workspace: Path,
    manifest: SnapshotManifest | dict[str, Any],
    changes: JournalChanges,
) -> list[dict[str, Any]]:
    """Show current drift and three-way evidence; legacy host snapshots are display-only."""
    if isinstance(manifest, SnapshotManifest):
        baseline = {entry.path: entry.sha256 for entry in manifest.files}
        preview = preview_rollback(workspace, manifest, changes.writes, interrupted_paths=changes.interrupted_paths)
    else:
        files = manifest.get("files")
        if not isinstance(files, dict):
            raise ToolError("unsupported snapshot manifest schema")
        baseline = {
            path: entry["sha256"] for path, entry in files.items()
            if isinstance(entry, dict) and isinstance(entry.get("sha256"), str)
        }
        preview = []

    entries = []
    seen = {item.path for item in preview}
    for rel, base in baseline.items():
        try:
            validate_cycle_relpath(rel)
            if rel in seen or _protected(rel):
                continue
            current = _current_sha(workspace, rel)
        except ToolError:
            continue  # Don't read/probe redirected legacy entries.
        if current != base:
            preview.append(RollbackItem(rel, "ignored", "not_journaled", base, None, current))
    for item in preview:
        if _protected(item.path) or (item.status == "ignored" and item.reason != "not_journaled"):
            continue
        if item.status == "unsafe" and item.reason == "unreadable_current":
            kind = "unknown"
        elif item.current_sha256 == item.base_sha256:
            if item.status == "safe":
                continue
            kind = "unchanged"
        elif item.base_sha256 is None:
            kind = "added"
        elif item.current_sha256 is None:
            kind = "deleted"
        else:
            kind = "modified"
        entries.append({**asdict(item), "status": kind, "rollback_status": item.status})
    return entries


def apply_rollback(
    workspace: Path,
    cycle_dir: Path,
    manifest: SnapshotManifest,
    receipts: Sequence[WriteReceipt | JournalWrite],
    *,
    resolutions: dict[str, Resolution] | None = None,
    target_paths: set[str] | None = None,
    interrupted_paths: frozenset[str] = frozenset(),
    expected_current: dict[str, str | None] | None = None,
    require_expected: bool = False,
) -> RollbackResult:
    """Apply only verified changes, with explicit compare-and-check for reviewed conflicts."""
    ws = Path(workspace)
    snap_by_path = _manifest_files(manifest)
    preview = preview_rollback(ws, manifest, receipts, target_paths=target_paths, interrupted_paths=interrupted_paths)
    choices = resolutions or {}
    expected = expected_current or {}
    for rel, choice in choices.items():
        validate_cycle_relpath(rel)
        if _protected(rel) or choice not in ("restore", "revert_agent", "keep_current"):
            raise ToolError("invalid rollback resolution")

    restored: list[str] = []
    deleted: list[str] = []
    kept: list[str] = []
    conflicts: list[str] = []
    ignored: list[str] = []

    for item in preview:
        rel = item.path
        choice = choices.get(rel)
        if item.status == "ignored":
            ignored.append(rel)
        elif choice == "keep_current":
            kept.append(rel)
        elif (rel in expected and expected[rel] != item.current_sha256
              or (item.status == "unsafe" and (
                  item.reason != "modified_externally" or choice not in ("restore", "revert_agent")
                  or (require_expected and rel not in expected)
              ))):
            conflicts.append(rel)
        elif item.reason == "already_at_base":
            kept.append(rel)
        else:
            try:
                if _current_sha(ws, rel) != item.current_sha256:
                    raise ConflictError("file changed during rollback")
                if (entry := snap_by_path.get(rel)) is None:
                    if item.current_sha256 is not None:
                        if not safe_unlink(ws, rel, expected_sha256=item.current_sha256):
                            raise ConflictError("file removed during rollback")
                        deleted.append(rel)
                else:
                    raw = load_snapshot_blob(cycle_dir, entry)
                    if type(entry.mode) is not int or not 0 <= entry.mode <= 0o7777:
                        raise ToolError("invalid snapshot mode")
                    space = os.statvfs(ws)
                    if space.f_bavail * space.f_frsize < len(raw) or (space.f_files and not space.f_favail):
                        raise ToolError("insufficient space to restore snapshot")
                    atomic_write_bytes(
                        Path(rel), raw, workspace=ws, mode=entry.mode & 0o777,
                        expected_base_sha256=item.current_sha256, expect_missing=item.current_sha256 is None,
                        create_parents=True,
                    )
                    restored.append(rel)
            except (ToolError, OSError):
                conflicts.append(rel)

    # An explicit resolution for an unjournaled path cannot authorize a rollback.
    reviewed = {item.path for item in preview}
    conflicts.extend(path for path in choices if path not in reviewed)
    return RollbackResult(tuple(restored), tuple(deleted), tuple(kept), tuple(conflicts), tuple(ignored))
