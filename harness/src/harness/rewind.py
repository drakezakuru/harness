"""Target-bound rewind from private write receipts and verified content blobs."""

from __future__ import annotations

import hmac
import json
import stat
from dataclasses import dataclass
from pathlib import Path

from harness.atomic_write import atomic_write_bytes, file_identity, safe_open_read_bytes, safe_unlink
from harness.port import ToolError
from harness.rollback import RollbackItem, RollbackResult
from harness.write_journal import MAX_VERSION_BYTES, WriteJournal, WriteRecord, read_version_blob


@dataclass(frozen=True)
class Version:
    digest: str | None
    mode: int | None


@dataclass(frozen=True)
class Entry:
    item: RollbackItem
    target: Version
    identity: tuple[int, int, int] | None
    current_mode: int | None


class History:
    def __init__(self, journal: WriteJournal) -> None:
        self.root = journal.journal_dir
        self.revision = journal.revision
        self.rows: list[WriteRecord] = []
        self.first: dict[str, Version] = {}
        self.latest: dict[str, Version] = {}
        pending: set[int] = set()
        for row in journal.records:
            if not row.versioned:
                raise ToolError("hash-only journal has no trusted rewind points")
            if row.phase == "before":
                pending.add(row.write_seq)
                continue
            pending.remove(row.write_seq)
            if row.phase == "aborted":
                continue
            before = Version(row.before_sha256, row.before_mode)
            after = Version(row.after_sha256, row.after_mode)
            previous = self.latest.get(row.rel_path)
            if previous is not None and previous != before:
                raise ToolError("rewind history is discontinuous after an external edit")
            self.first.setdefault(row.rel_path, before)
            self.latest[row.rel_path] = after
            self.rows.append(row)
        if pending:
            raise ToolError("rewind history contains an interrupted write")

    def targets(self, seq: int) -> dict[str, Version]:
        if not self.rows or (seq and all(row.write_seq != seq for row in self.rows)):
            raise ToolError("rewind point is not available")
        versions = self.first.copy()
        for row in self.rows:
            if row.write_seq > seq:
                break
            versions[row.rel_path] = Version(row.after_sha256, row.after_mode)
        return versions

    def points(self) -> list[dict[str, int]]:
        if not self.rows:
            return []
        # Verify each blob at most once. A point needs every file's version at that sequence.
        versions = self.first.copy()
        validity: dict[str, bool] = {}
        def valid(version: Version) -> bool:
            if version.digest is not None and version.digest not in validity:
                try:
                    read_version_blob(self.root, version.digest)
                except ToolError:
                    validity[version.digest] = False
                else:
                    validity[version.digest] = True
            return version.digest is None or validity[version.digest]
        invalid = sum(not valid(version) for version in versions.values())
        points = [{"targetWriteSeq": 0, "step": 0}] if not invalid else []
        for row in self.rows:
            invalid -= not valid(versions[row.rel_path])
            version = Version(row.after_sha256, row.after_mode)
            versions[row.rel_path] = version
            invalid += not valid(version)
            if not invalid:
                points.append({"targetWriteSeq": row.write_seq, "step": row.step})
        return points

    def preview(self, workspace: Path, seq: int, selected: set[str] | None) -> list[Entry]:
        versions = self.targets(seq)
        if selected is not None and not selected <= versions.keys():
            raise ToolError("rollback path is outside trusted history")
        entries = []
        for path, target in sorted(versions.items()):
            if selected is not None and path not in selected:
                continue
            if target.digest is not None:
                read_version_blob(self.root, target.digest)
            latest = self.latest[path]
            identity = None
            try:
                _, digest, info = safe_open_read_bytes(workspace, path, max_bytes=MAX_VERSION_BYTES)
                mode = stat.S_IMODE(info.st_mode)
                identity = file_identity(info)
            except ToolError as exc:
                if not isinstance(exc.__cause__, FileNotFoundError):
                    raise ToolError("cannot read the current version for rewind") from exc
                digest = mode = None
            current = Version(digest, mode)
            if current == target:
                status, reason = "safe", "already_at_base"
            elif current == latest:
                status, reason = "safe", "matches_cycle_result"
            else:
                status, reason = "unsafe", "modified_externally"
            entries.append(Entry(RollbackItem(path, status, reason, target.digest, latest.digest, digest),
                                 target, identity, mode))
        return entries


def proof(key: bytes, workspace: Path, cycle: str, seq: int, revision: str | None,
          entries: list[Entry]) -> str:
    observation = [[e.item.path, e.target.digest, e.target.mode, e.item.current_sha256,
                    e.current_mode, e.identity] for e in entries]
    payload = json.dumps([str(workspace), cycle, seq, revision, observation], ensure_ascii=True,
                         separators=(",", ":")).encode()
    return hmac.digest(key, payload, "sha256").hex()


def apply(workspace: Path, history: History, entries: list[Entry], choices: dict,
          expectations: dict) -> RollbackResult:
    paths = {entry.item.path for entry in entries}
    if (choices.keys() | expectations.keys()) - paths:
        raise ToolError("rollback resolution is outside the preview")
    restored, deleted, kept, conflicts = [], [], [], []
    for entry in entries:
        item = entry.item
        path, choice = item.path, choices.get(item.path)
        if choice == "keep_current" or item.reason == "already_at_base":
            kept.append(path)
            continue
        if ((path in expectations and expectations[path] != item.current_sha256)
                or (item.status == "unsafe" and choice not in {"restore", "revert_agent"})):
            conflicts.append(path)
            continue
        try:
            if entry.target.digest is None:
                if not safe_unlink(workspace, path, expected_sha256=item.current_sha256,
                                   expected_identity=entry.identity):
                    raise ToolError("file disappeared during rewind")
                deleted.append(path)
            else:
                raw = read_version_blob(history.root, entry.target.digest)
                atomic_write_bytes(Path(path), raw, workspace=workspace, mode=entry.target.mode,
                                   expected_base_sha256=item.current_sha256, expect_missing=entry.identity is None,
                                   expected_identity=entry.identity, create_parents=False)
                restored.append(path)
        except (ToolError, OSError):
            conflicts.append(path)
    return RollbackResult(tuple(restored), tuple(deleted), tuple(kept), tuple(conflicts), ())
