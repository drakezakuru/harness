"""Target-bound rewind from private write receipts and verified content blobs.

`SessionRewind` is the session-level surface (S132-12/S135-08/S135-09): it lists the
same write-journal points, restores files through `History`/`apply`, and offers the
append-only conversation side — a fork of the session cut at the checkpoint of the
chosen write. History is never deleted: a `restore` event is appended to the original
journal and every repeated restore creates another fork.
"""

from __future__ import annotations

import copy
import hmac
import json
import os
import stat
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from .atomic_write import atomic_write_bytes, file_identity, safe_open_read_bytes, safe_unlink
from .port import ToolError
from .rollback import RollbackItem, RollbackResult
from .session import (
    READABLE_VERSIONS,
    SESSION_ID,
    Session,
    StateBookmark,
    UserTurn,
    fork_session_at_turn,
    list_bookmarks,
    list_user_turns,
    read_rewind_history,
    resolve_bookmark,
    save_bookmark,
    validate_bookmark_tag,
)
from .snapshot import (
    SAFE_GIT_FLAGS,
    ScopedShadowSnapshot,
    capture_scoped_shadow_snapshot,
    restore_shadow_snapshot,
    DeadEndNote,
    build_safe_git_command,
    format_dead_end_note,
    read_dead_end_notes,
    record_dead_end_note,
    run_safe_git,
)
from .write_journal import MAX_VERSION_BYTES, WriteJournal, WriteRecord, read_version_blob


class RewindMode(str, Enum):
    """Explicit `/rewind` (`Esc Esc`) rollback modes (H08-S01-07 / H08-S03-10)."""

    CONVERSATION_AND_FILES = "conversation_and_files"
    CONVERSATION_ONLY = "conversation_only"
    FILES_ONLY = "files_only"


_LEGACY_MODE_MAP: dict[str, tuple[str, RewindMode]] = {
    "files": ("files", RewindMode.FILES_ONLY),
    "files_only": (RewindMode.FILES_ONLY.value, RewindMode.FILES_ONLY),
    "files-only": (RewindMode.FILES_ONLY.value, RewindMode.FILES_ONLY),
    "task": ("task", RewindMode.CONVERSATION_ONLY),
    "task_only": ("task", RewindMode.CONVERSATION_ONLY),
    "task-only": ("task", RewindMode.CONVERSATION_ONLY),
    "conversation": ("task", RewindMode.CONVERSATION_ONLY),
    "conversation_only": (RewindMode.CONVERSATION_ONLY.value, RewindMode.CONVERSATION_ONLY),
    "conversation-only": (RewindMode.CONVERSATION_ONLY.value, RewindMode.CONVERSATION_ONLY),
    "both": ("both", RewindMode.CONVERSATION_AND_FILES),
    "conversation_and_files": (RewindMode.CONVERSATION_AND_FILES.value, RewindMode.CONVERSATION_AND_FILES),
    "conversation-and-files": (RewindMode.CONVERSATION_AND_FILES.value, RewindMode.CONVERSATION_AND_FILES),
}


def normalize_rewind_mode(mode: str | RewindMode) -> RewindMode:
    """Normalize legacy or explicit `/rewind` mode spellings into a `RewindMode`."""
    if isinstance(mode, RewindMode):
        return mode
    if not isinstance(mode, str):
        raise ToolError("unknown rewind mode")
    pair = _LEGACY_MODE_MAP.get(mode.strip().lower())
    if pair is None:
        raise ToolError("unknown rewind mode")
    return pair[1]


def _resolve_mode_pair(mode: str | RewindMode) -> tuple[str, RewindMode]:
    if isinstance(mode, RewindMode):
        return mode.value, mode
    if not isinstance(mode, str):
        raise ToolError("unknown rewind mode")
    pair = _LEGACY_MODE_MAP.get(mode.strip().lower())
    if pair is None:
        raise ToolError("unknown rewind mode")
    return pair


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
    rewind_mode: RewindMode | None = None
    dead_end_note: str | None = None


@dataclass(frozen=True)
class EditAndResendResult:
    """Outcome of atomic `/rewind` edit-and-resend on a prior user turn."""

    session_id: str
    turn_index: int
    previous_content: str
    new_content: str
    rewind_mode: RewindMode
    write_seq: int | None = None
    messages: tuple[dict[str, Any], ...] = ()
    restored: tuple[str, ...] = ()
    deleted: tuple[str, ...] = ()
    kept: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()
    fork: str | None = None
    dead_end_note: str | None = None


def _validated_session_dir(session_dir: Path | str, *, message: str = "invalid session id for rewind") -> Path:
    """Require one direct, non-symlinked session directory component and plain session files."""
    path = Path(session_dir)
    if not SESSION_ID.fullmatch(path.name):
        raise ToolError(message)
    if os.path.normpath(os.fspath(path)) != os.fspath(path):
        raise ToolError(message)
    try:
        absolute = Path(os.path.abspath(os.fspath(path)))
        if path.is_symlink() or path.resolve(strict=False) != absolute:
            raise ToolError(message)
    except ToolError:
        raise
    except (OSError, RuntimeError) as exc:
        raise ToolError(message) from exc
    for name in ("checkpoint.json", "checkpoints.jsonl", "session.jsonl", "transcript.jsonl"):
        candidate = path / name
        try:
            st = os.lstat(candidate)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ToolError(message) from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ToolError(message)
    return path


class SessionRewind:
    """Session-scoped rewind: write-journal file points plus conversation checkpoints.

    File semantics stay those of `History.targets(seq)` (state after write `seq`); the
    conversation snapshot captured for the same write is the checkpoint written before
    that write was published. `--to 0` is the initial file state and the conversation
    before the first write.
    """

    def __init__(self, session_dir: Path, workspace: Path) -> None:
        self.session_dir = _validated_session_dir(session_dir)
        self.workspace = Path(workspace)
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

    def capture_shadow(self, store_dir: Path, *, paths: tuple[str, ...]) -> ScopedShadowSnapshot:
        """Explicit optional shadow backend; ordinary write-journal rewind stays unchanged."""
        return capture_scoped_shadow_snapshot(self.workspace, store_dir, session_id=self.session_dir.name, paths=paths)

    def apply_shadow(
        self, store_dir: Path, snapshot: ScopedShadowSnapshot, *, expected: dict[str, str | None],
    ) -> tuple[str, ...]:
        """Restore only reviewed paths whose current hashes still match the review."""
        ws = self.workspace.resolve(strict=True)
        if (snapshot.session_id != self.session_dir.name or snapshot.workspace != ws
                or snapshot.ref.session_id != snapshot.session_id or set(expected) != set(snapshot.paths)
                or store_dir.resolve().is_relative_to(ws)):
            raise ToolError("shadow restore does not match this workspace and reviewed selection")
        with tempfile.TemporaryDirectory(prefix="sqwidix-shadow-restore-") as temp:
            stage = Path(temp)
            restored = restore_shadow_snapshot(stage, store_dir, snapshot.ref)
            if set(restored) != set(snapshot.paths):
                raise ToolError("shadow snapshot paths do not match this review")
            prepared: list[tuple[str, bytes, int, tuple[int, int, int] | None]] = []
            for rel in snapshot.paths:
                data, _, target = safe_open_read_bytes(stage, rel, max_bytes=16 * 1024 * 1024)
                try:
                    _, current, st = safe_open_read_bytes(ws, rel, max_bytes=16 * 1024 * 1024)
                except FileNotFoundError:
                    current, identity = None, None
                else:
                    identity = file_identity(st)
                if expected[rel] != current:
                    raise ToolError(f"shadow restore conflict: {rel}")
                prepared.append((rel, data, stat.S_IMODE(target.st_mode) & 0o777, identity))
            for rel, data, mode, identity in prepared:
                atomic_write_bytes(ws / rel, data, workspace=ws, mode=mode, create_parents=True,
                                   expected_base_sha256=expected[rel], expected_identity=identity,
                                   expect_missing=expected[rel] is None, max_preimage_bytes=16 * 1024 * 1024)
            return tuple(sorted(restored))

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

    def _create_fork(
        self,
        seq: int,
        snapshot: dict[str, Any],
        mode: str,
        *,
        formatted_dead_end_note: str | None = None,
    ) -> str:
        fork_id = self._next_fork_id()
        fork_dir = self.session_dir.parent / fork_id
        step = int(snapshot["checkpoint"].get("step") or 0)
        source_lines = self._read_jsonl_lines(self.session_dir / "session.jsonl")
        keep = max(0, min(int(snapshot.get("session_seq") or 0), len(source_lines)))
        marker = {"agent": "root", "step": step, "kind": "restore", "mode": mode,
                  "to_write_seq": seq, "from_session": self.session_dir.name, "fork": True}
        if formatted_dead_end_note:
            marker["dead_end_note"] = formatted_dead_end_note
        journal = "".join(line + "\n" for line in source_lines[:keep]) + json.dumps(marker, ensure_ascii=False) + "\n"
        transcript = self._fork_transcript(step)
        checkpoint = copy.deepcopy(dict(snapshot["checkpoint"]))
        if formatted_dead_end_note and isinstance(checkpoint.get("messages"), list):
            checkpoint["messages"].append({"role": "system", "content": formatted_dead_end_note})
        checkpoint.update({"rewound_from": self.session_dir.name, "restore_mode": mode,
                           "restore_write_seq": seq,
                           "restored_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
        if formatted_dead_end_note:
            checkpoint["dead_end_note"] = formatted_dead_end_note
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
                       result: RollbackResult | None,
                       rewind_mode: RewindMode | None = None,
                       dead_end_note: str | None = None) -> int:
        """Append a restore event to the original journal; earlier events are never rewritten."""
        event: dict[str, Any] = {"agent": "root", "kind": "restore", "rewind": True, "mode": mode,
                                 "to_write_seq": seq, "fork": fork, "dry_run": False}
        if rewind_mode is not None:
            event["rewind_mode"] = rewind_mode.value
        if dead_end_note:
            event["dead_end_note"] = dead_end_note
        if result is not None:
            event.update({"restored": list(result.restored), "deleted": list(result.deleted),
                          "kept": list(result.kept), "conflicts": list(result.conflicts)})
        event_seq = self._session_lines() + 1
        Session(self.session_dir.parent, self.session_dir.name).append_step(event)
        return event_seq

    def restore(
        self,
        seq: int,
        mode: str | RewindMode = "files",
        *,
        dry_run: bool = False,
        dead_end_note: str | DeadEndNote | None = None,
    ) -> SessionRestore:
        """One rewind: files_only, conversation_only, or conversation_and_files. Never deletes prior history."""
        mode_label, rewind_mode = _resolve_mode_pair(mode)
        do_files = rewind_mode in (RewindMode.FILES_ONLY, RewindMode.CONVERSATION_AND_FILES)
        do_conversation = rewind_mode in (RewindMode.CONVERSATION_ONLY, RewindMode.CONVERSATION_AND_FILES)

        entries = self.plan_files(seq) if do_files else []
        snapshot = self.conversation(seq) if do_conversation else None
        if do_conversation and snapshot is None:
            raise ToolError("conversation rewind point is not available")
        plan = tuple({"path": entry.item.path, "status": entry.item.status, "reason": entry.item.reason}
                     for entry in entries)
        messages = len(snapshot["checkpoint"].get("messages") or []) if snapshot else 0
        formatted_note = _format_optional_dead_end_note(dead_end_note, target_ref=f"seq:{seq}")
        if dry_run:
            return SessionRestore(
                mode=mode_label,
                write_seq=seq,
                dry_run=True,
                plan=plan,
                conversation_messages=messages,
                rewind_mode=rewind_mode,
                dead_end_note=formatted_note,
            )
        if dead_end_note is not None:
            _persist_dead_end_note(self.session_dir, dead_end_note, target_ref=f"seq:{seq}")
        fork_id = (
            self._create_fork(seq, snapshot, mode_label, formatted_dead_end_note=formatted_note)
            if snapshot is not None
            else None
        )
        result = self.apply_files(seq) if do_files else None
        event_seq = self.record_restore(
            mode=mode_label,
            seq=seq,
            fork=fork_id,
            result=result,
            rewind_mode=rewind_mode,
            dead_end_note=formatted_note,
        )
        return SessionRestore(
            mode=mode_label,
            write_seq=seq,
            restored=result.restored if result else (),
            deleted=result.deleted if result else (),
            kept=result.kept if result else (),
            conflicts=result.conflicts if result else (),
            plan=plan,
            fork=fork_id,
            event_seq=event_seq,
            conversation_messages=messages + (1 if (formatted_note and snapshot is not None) else 0),
            rewind_mode=rewind_mode,
            dead_end_note=formatted_note,
        )

    def save_bookmark(
        self,
        tag: str,
        *,
        write_seq: int | None = None,
        snapshot_ref: str | None = None,
        turn_index: int | None = None,
        note: str = "",
    ) -> StateBookmark:
        """Save a named state bookmark (`/resume save <tag>`) for this session."""
        return save_bookmark(
            self.session_dir,
            tag,
            session_seq=self._session_lines(),
            write_seq=write_seq,
            snapshot_ref=snapshot_ref,
            turn_index=turn_index,
            note=note,
        )

    def list_bookmarks(self) -> list[StateBookmark]:
        """List named state bookmarks saved for this session."""
        return list_bookmarks(self.session_dir)

    def resolve_bookmark(self, tag: str) -> StateBookmark | None:
        """Resolve a named state bookmark by tag."""
        return resolve_bookmark(self.session_dir, tag)

    def restore_bookmark(
        self,
        tag: str,
        mode: str | RewindMode = RewindMode.CONVERSATION_AND_FILES,
        *,
        dry_run: bool = False,
        dead_end_note: str | DeadEndNote | None = None,
    ) -> SessionRestore:
        """Resolve a named bookmark and restore to its recorded `write_seq`."""
        bm = self.resolve_bookmark(tag)
        if bm is None:
            raise ToolError(f"bookmark not found: {tag}")
        return self.restore(bm.write_seq, mode, dry_run=dry_run, dead_end_note=dead_end_note)

    def list_user_turns(self) -> list[UserTurn]:
        """List prior user turns in this session for `/rewind` backtrack navigation."""
        return list_user_turns(self.session_dir)

    def fork_at_turn(
        self,
        turn_index: int,
        *,
        new_session_id: str | None = None,
        include_turn: bool = True,
    ) -> str:
        """Fork a child session from a prior user turn without mutating this parent session."""
        return fork_session_at_turn(
            self.session_dir,
            turn_index,
            new_session_id=new_session_id,
            include_turn=include_turn,
        )

    def edit_and_resend(
        self,
        turn_index: int,
        new_content: str,
        *,
        mode: str | RewindMode = RewindMode.CONVERSATION_AND_FILES,
        dead_end_note: str | DeadEndNote | None = None,
        create_fork: bool = False,
        allow_conflicts: bool = False,
        snapshot_restore_fn: Callable[[], Any] | None = None,
    ) -> EditAndResendResult:
        """Edit a prior user turn and atomically rewind session + snapshot state on submit."""
        return edit_and_resend(
            self.session_dir,
            self.workspace,
            turn_index,
            new_content,
            mode=mode,
            dead_end_note=dead_end_note,
            create_fork=create_fork,
            allow_conflicts=allow_conflicts,
            snapshot_restore_fn=snapshot_restore_fn,
        )


def _format_optional_dead_end_note(
    dead_end_note: str | DeadEndNote | None,
    *,
    target_ref: str = "",
) -> str | None:
    if dead_end_note is None:
        return None
    return format_dead_end_note(dead_end_note, target_ref=target_ref)


def _persist_dead_end_note(
    session_dir: Path,
    dead_end_note: str | DeadEndNote,
    *,
    target_ref: str = "",
) -> DeadEndNote:
    if isinstance(dead_end_note, DeadEndNote):
        return record_dead_end_note(
            session_dir,
            dead_end_note.hypothesis,
            dead_end_note.failure_reason,
            target_ref=dead_end_note.target_ref or target_ref,
        )
    return record_dead_end_note(session_dir, str(dead_end_note), target_ref=target_ref)


def edit_and_resend(
    session_dir: Path | str,
    workspace: Path | str,
    turn_index: int,
    new_content: str,
    *,
    mode: str | RewindMode = RewindMode.CONVERSATION_AND_FILES,
    dead_end_note: str | DeadEndNote | None = None,
    create_fork: bool = False,
    allow_conflicts: bool = False,
    snapshot_restore_fn: Callable[[], Any] | None = None,
) -> EditAndResendResult:
    """Atomic `/rewind` edit-and-resend on a prior user turn (H08-S01-07 / H08-S03-10).

    1. Validates the target turn, replacement text, and `RewindMode`.
    2. When `mode` includes files (`CONVERSATION_AND_FILES` or `FILES_ONLY`), plans and
       validates file rollback BEFORE mutating session state so conflicts or snapshot
       errors abort atomically with zero session corruption.
    3. When `mode` includes conversation (`CONVERSATION_AND_FILES` or `CONVERSATION_ONLY`),
       atomically writes the rewound checkpoint (or creates a child fork if `create_fork=True`)
       with the edited user turn and optional `<dead-end-note>`.
    """
    sdir = _validated_session_dir(session_dir, message="invalid session id for edit_and_resend")
    ws = Path(workspace)
    if not isinstance(new_content, str) or not new_content.strip():
        raise ValueError("new_content must be a non-empty string")
    if type(turn_index) is not int or turn_index < 0:
        raise ValueError("turn_index must be a non-negative int")

    rewind_mode = normalize_rewind_mode(mode)
    do_files = rewind_mode in (RewindMode.FILES_ONLY, RewindMode.CONVERSATION_AND_FILES)
    do_conversation = rewind_mode in (RewindMode.CONVERSATION_ONLY, RewindMode.CONVERSATION_AND_FILES)

    turns = list_user_turns(sdir)
    if turn_index >= len(turns):
        raise ValueError(f"turn_index {turn_index} out of range (found {len(turns)} user turns)")
    target = turns[turn_index]

    cp_path = sdir / "checkpoint.json"
    try:
        checkpoint = json.loads(cp_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ToolError("cannot read checkpoint for edit_and_resend") from exc
    if not isinstance(checkpoint, dict) or checkpoint.get("version") not in READABLE_VERSIONS:
        raise ToolError("unsupported checkpoint version for edit_and_resend")
    raw_messages = checkpoint.get("messages")
    if not isinstance(raw_messages, list) or target.message_index < 0 or target.message_index >= len(raw_messages):
        raise ToolError("target turn is missing from checkpoint messages")

    target_write_seq = target.write_seq if target.write_seq is not None else 0
    formatted_note = _format_optional_dead_end_note(dead_end_note, target_ref=f"turn:{turn_index}")

    # Phase 1: Validate & apply file/snapshot rewind BEFORE mutating session checkpoint.
    restored: tuple[str, ...] = ()
    deleted: tuple[str, ...] = ()
    kept: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()
    if do_files:
        if snapshot_restore_fn is not None:
            snapshot_restore_fn()
        else:
            journal = WriteJournal(sdir)
            if journal.records:
                sr = SessionRewind(sdir, ws)
                entries = sr.plan_files(target_write_seq)
                unsafe = tuple(e.item.path for e in entries if e.item.status == "unsafe")
                if unsafe and not allow_conflicts:
                    raise ToolError(f"atomic edit_and_resend aborted due to file conflicts: {', '.join(unsafe)}")
                res = sr.apply_files(target_write_seq)
                restored, deleted, kept, conflicts = res.restored, res.deleted, res.kept, res.conflicts
                if conflicts and not allow_conflicts:
                    raise ToolError(
                        f"atomic edit_and_resend aborted due to file conflicts: {', '.join(conflicts)}"
                    )

    # Phase 2: Persist optional <dead-end-note> and commit conversation state atomically.
    if dead_end_note is not None:
        _persist_dead_end_note(sdir, dead_end_note, target_ref=f"turn:{turn_index}")

    new_messages: list[dict[str, Any]] = copy.deepcopy(raw_messages[: target.message_index])
    if formatted_note:
        new_messages.append({"role": "system", "content": formatted_note})
    edited_msg = copy.deepcopy(raw_messages[target.message_index])
    edited_msg["content"] = new_content
    new_messages.append(edited_msg)

    fork_id: str | None = None
    if do_conversation:
        if create_fork:
            fork_id = fork_session_at_turn(sdir, turn_index, include_turn=False)
            fork_cp_path = sdir.parent / fork_id / "checkpoint.json"
            fork_cp = json.loads(fork_cp_path.read_text(encoding="utf-8"))
            fork_cp["messages"] = new_messages
            fork_cp["step"] = target.step
            fork_cp["write_seq"] = target_write_seq
            fork_cp["last_checkpoint_reason"] = "edit_and_resend"
            if formatted_note:
                fork_cp["dead_end_note"] = formatted_note
            atomic_write_bytes(
                fork_cp_path,
                json.dumps(fork_cp, ensure_ascii=False, default=str).encode("utf-8"),
                mode=0o600,
            )
        else:
            updated_cp = copy.deepcopy(checkpoint)
            updated_cp["messages"] = new_messages
            updated_cp["step"] = target.step
            updated_cp["write_seq"] = target_write_seq
            updated_cp["last_checkpoint_reason"] = "edit_and_resend"
            updated_cp["edited_turn_index"] = turn_index
            if formatted_note:
                updated_cp["dead_end_note"] = formatted_note
            atomic_write_bytes(
                cp_path,
                json.dumps(updated_cp, ensure_ascii=False, default=str).encode("utf-8"),
                mode=0o600,
            )

    event: dict[str, Any] = {
        "agent": "root",
        "kind": "edit_and_resend",
        "rewind": True,
        "rewind_mode": rewind_mode.value,
        "turn_index": turn_index,
        "to_write_seq": target_write_seq,
        "fork": fork_id,
        "restored": list(restored),
        "deleted": list(deleted),
        "kept": list(kept),
        "conflicts": list(conflicts),
    }
    if formatted_note:
        event["dead_end_note"] = formatted_note
    Session(sdir.parent, sdir.name).append_step(event)

    return EditAndResendResult(
        session_id=sdir.name,
        turn_index=turn_index,
        previous_content=target.content,
        new_content=new_content,
        rewind_mode=rewind_mode,
        write_seq=target_write_seq,
        messages=tuple(new_messages) if do_conversation else tuple(raw_messages),
        restored=restored,
        deleted=deleted,
        kept=kept,
        conflicts=conflicts,
        fork=fork_id,
        dead_end_note=formatted_note,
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
