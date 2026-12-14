"""Target-bound rewind from private write receipts and verified content blobs.

`SessionRewind` is the session-level surface (S132-12/S135-08/S135-09): it lists the
same write-journal points, restores files through `History`/`apply`, and offers the
append-only conversation side — a fork of the session cut at the checkpoint of the
chosen write. History is never deleted: a `restore` event is appended to the original
journal and every repeated restore creates another fork.
"""

from __future__ import annotations

import hmac
import json
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness.atomic_write import atomic_write_bytes, file_identity, safe_open_read_bytes, safe_unlink
from harness.port import ToolError
from harness.rollback import RollbackItem, RollbackResult
from harness.session import READABLE_VERSIONS, SESSION_ID, Session, read_rewind_history
from harness.snapshot import SAFE_GIT_FLAGS, build_safe_git_command, run_safe_git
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


@dataclass(frozen=True)
class SessionRestore:
    mode: str
    write_seq: int
    dry_run: bool = False
    restored: tuple[str, ...] = ()
    deleted: tuple[str, ...] = ()
    kept: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()
    plan: tuple[dict[str, str], ...] = ()
    fork: str | None = None
    event_seq: int | None = None
    conversation_messages: int = 0


class SessionRewind:
    """Session-scoped rewind: write-journal file points plus conversation checkpoints.

    File semantics stay those of `History.targets(seq)` (state after write `seq`); the
    conversation snapshot captured for the same write is the checkpoint written before
    that write was published. `--to 0` is the initial file state and the conversation
    before the first write.
    """

    def __init__(self, session_dir: Path, workspace: Path) -> None:
        self.session_dir = Path(session_dir)
        self.workspace = Path(workspace)
        if not SESSION_ID.fullmatch(self.session_dir.name):
            raise ToolError("invalid session id for rewind")
        self.journal = WriteJournal(self.session_dir)
        self.history = History(self.journal)
        self.rows_by_seq = {row.write_seq: row for row in self.history.rows}
        self.snapshots = {int(row["write_seq"]): row for row in read_rewind_history(self.session_dir)}

    def _current_checkpoint(self) -> dict[str, Any] | None:
        try:
            data = json.loads((self.session_dir / "checkpoint.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("version") not in READABLE_VERSIONS:
            return None
        return data

    def _session_lines(self) -> int:
        try:
            with open(self.session_dir / "session.jsonl", "rb") as fh:
                return sum(1 for _ in fh)
        except OSError:
            return 0

    def points(self) -> list[dict[str, Any]]:
        """Valid file points enriched with the affected file, timestamp and conversation flag."""
        valid = {int(p["targetWriteSeq"]): int(p["step"]) for p in self.history.points()}
        out: list[dict[str, Any]] = []
        for seq in sorted(set(valid) | (set(self.snapshots) & set(self.rows_by_seq))):
            row = self.rows_by_seq.get(seq)
            snapshot = self.conversation(seq)
            out.append({
                "write_seq": seq,
                "step": valid.get(seq, int(row.step) if row is not None else 0),
                "ts": row.ts if row is not None else None,
                "path": row.rel_path if row is not None else None,
                "tracked_files": len(self.history.first),
                "files_available": seq in valid,
                "conversation": snapshot is not None,
                "conversation_messages": len(snapshot["checkpoint"].get("messages") or []) if snapshot else 0,
                "session_seq": int(snapshot["session_seq"]) if snapshot else None,
            })
        return out

    def conversation(self, seq: int) -> dict[str, Any] | None:
        """Append-only checkpoint snapshot for the write point, if it was captured."""
        row = self.snapshots.get(seq)
        if row is not None:
            return row
        if seq == 0 and self.snapshots:
            # The earliest snapshot is the checkpoint before the first write: the initial conversation.
            return self.snapshots[min(self.snapshots)]
        checkpoint = self._current_checkpoint()
        if (checkpoint is not None and int(checkpoint.get("write_seq") or 0) == seq
                and isinstance(checkpoint.get("messages"), list)):
            return {"kind": "rewind_point", "write_seq": seq, "step": int(checkpoint.get("step") or 0),
                    "session_seq": self._session_lines(), "checkpoint": checkpoint, "source": "checkpoint"}
        return None

    def plan_files(self, seq: int) -> list[Entry]:
        return self.history.preview(self.workspace, seq, None)

    def apply_files(self, seq: int) -> RollbackResult:
        entries = self.plan_files(seq)
        expectations = {entry.item.path: entry.item.current_sha256 for entry in entries}
        return apply(self.workspace, self.history, entries, {}, expectations)

    def fork(self, seq: int, *, mode: str) -> str:
        snapshot = self.conversation(seq)
        if snapshot is None:
            raise ToolError("conversation rewind point is not available")
        return self._create_fork(seq, snapshot, mode)

    def _next_fork_id(self) -> str:
        base = self.session_dir.name
        for n in range(1, 10000):
            suffix = f"-fork-{n:02d}"
            candidate = base[:64 - len(suffix)] + suffix if len(base) + len(suffix) > 64 else base + suffix
            if not (self.session_dir.parent / candidate).exists():
                return candidate
        raise ToolError("fork name space is exhausted")

    def _create_fork(self, seq: int, snapshot: dict[str, Any], mode: str) -> str:
        fork_id = self._next_fork_id()
        fork_dir = self.session_dir.parent / fork_id
        step = int(snapshot["checkpoint"].get("step") or 0)
        source_lines = self._read_jsonl_lines(self.session_dir / "session.jsonl")
        keep = max(0, min(int(snapshot.get("session_seq") or 0), len(source_lines)))
        marker = {"agent": "root", "step": step, "kind": "restore", "mode": mode,
                  "to_write_seq": seq, "from_session": self.session_dir.name, "fork": True}
        journal = "".join(line + "\n" for line in source_lines[:keep]) + json.dumps(marker, ensure_ascii=False) + "\n"
        transcript = self._fork_transcript(step)
        checkpoint = dict(snapshot["checkpoint"])
        checkpoint.update({"rewound_from": self.session_dir.name, "restore_mode": mode,
                           "restore_write_seq": seq,
                           "restored_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
        try:
            fork_dir.mkdir(mode=0o700, exist_ok=False)
            atomic_write_bytes(fork_dir / "session.jsonl", journal.encode("utf-8"), mode=0o600)
            if transcript:
                atomic_write_bytes(fork_dir / "transcript.jsonl", transcript.encode("utf-8"), mode=0o600)
            atomic_write_bytes(fork_dir / "checkpoint.json",
                               json.dumps(checkpoint, ensure_ascii=False, default=str).encode("utf-8"),
                               mode=0o600)
        except (OSError, ValueError):
            import shutil

            shutil.rmtree(fork_dir, ignore_errors=True)
            raise
        return fork_id

    def _read_jsonl_lines(self, path: Path) -> list[str]:
        try:
            return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        except OSError:
            return []

    def _fork_transcript(self, step: int) -> str:
        lines: list[str] = []
        for line in self._read_jsonl_lines(self.session_dir / "transcript.jsonl"):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            record_step = row.get("step")
            if type(record_step) is int and record_step <= step:
                lines.append(line)
        return "".join(line + "\n" for line in lines)

    def record_restore(self, *, mode: str, seq: int, fork: str | None,
                       result: RollbackResult | None) -> int:
        """Append a restore event to the original journal; earlier events are never rewritten."""
        event: dict[str, Any] = {"agent": "root", "kind": "restore", "rewind": True, "mode": mode,
                                 "to_write_seq": seq, "fork": fork, "dry_run": False}
        if result is not None:
            event.update({"restored": list(result.restored), "deleted": list(result.deleted),
                          "kept": list(result.kept), "conflicts": list(result.conflicts)})
        event_seq = self._session_lines() + 1
        Session(self.session_dir.parent, self.session_dir.name).append_step(event)
        return event_seq

    def restore(self, seq: int, mode: str = "files", *, dry_run: bool = False) -> SessionRestore:
        """One rewind: files, task (conversation fork), or both. Never deletes prior history."""
        mode = {"task_only": "task", "task-only": "task", "conversation": "task", "files": "files",
                "task": "task", "both": "both"}.get(mode, mode)
        if mode not in {"files", "task", "both"}:
            raise ToolError("unknown rewind mode")
        entries = self.plan_files(seq) if mode != "task" else []
        snapshot = self.conversation(seq) if mode != "files" else None
        if mode != "files" and snapshot is None:
            raise ToolError("conversation rewind point is not available")
        plan = tuple({"path": entry.item.path, "status": entry.item.status, "reason": entry.item.reason}
                     for entry in entries)
        messages = len(snapshot["checkpoint"].get("messages") or []) if snapshot else 0
        if dry_run:
            return SessionRestore(mode=mode, write_seq=seq, dry_run=True, plan=plan,
                                  conversation_messages=messages)
        fork_id = self._create_fork(seq, snapshot, mode) if snapshot is not None else None
        result = self.apply_files(seq) if mode != "task" else None
        event_seq = self.record_restore(mode=mode, seq=seq, fork=fork_id, result=result)
        return SessionRestore(
            mode=mode,
            write_seq=seq,
            restored=result.restored if result else (),
            deleted=result.deleted if result else (),
            kept=result.kept if result else (),
            conflicts=result.conflicts if result else (),
            plan=plan,
            fork=fork_id,
            event_seq=event_seq,
            conversation_messages=messages,
        )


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
