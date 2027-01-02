"""Simple profile: per-step project snapshots and one-step undo/redo."""

from __future__ import annotations

import json
import os
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .atomic_write import ConflictError, atomic_write_bytes, safe_open_read_bytes, safe_unlink
from .cycle import (
    CycleBusy, CycleProtocolError, CycleRegistry,
    _cycle_id_component, _token_hex, folder_token_for, is_pid_alive, process_start_time, utc_now_iso,
)
from .port import ToolError


class UndoUnavailable(RuntimeError):
    """No previous step snapshot is available (`S133-13` simple profile)."""

    code = "undo_unavailable"


class UndoConflict(RuntimeError):
    """The workspace changed after the current step snapshot; undo would overwrite it."""

    code = "undo_conflict"


class RedoUnavailable(RuntimeError):
    """No next step snapshot is available (`S133-13` simple profile)."""

    code = "redo_unavailable"


class RedoConflict(RuntimeError):
    """The workspace changed after the current step snapshot; redo would overwrite it."""

    code = "redo_conflict"


class SimpleWorkspaceLock:
    """Lightweight per-workspace lock for the `simple` profile (`S133-13`).

    It replaces `CycleRegistry.claim` for concurrency control without creating a
    cycle directory, token or event ledger. Hold the same per-workspace lock as
    advanced for the whole operation, plus a temporary 0600 ownership marker
    in the host state directory for stale-owner recovery.
    """

    MAX_LOCK_BYTES = 4096

    def __init__(self, state_dir: Path, workspace: Path, cycle_id: str) -> None:
        self.state_dir = Path(os.path.realpath(state_dir))
        self.workspace = Path(os.path.realpath(workspace))
        self._guard: ExitStack | None = None
        self.cycle_id = _cycle_id_component(cycle_id)
        self.path = self.state_dir / f"cycle-{_token_hex(self.folder_token)}.lock"
        self._digest: str | None = None

    @property
    def folder_token(self) -> str:
        return folder_token_for(self.workspace)

    def is_held_by_live_process(self) -> bool:
        """Read-only probe: True only for an unchanged lock with a live PID/start time."""
        try:
            raw, _, _ = safe_open_read_bytes(
                self.state_dir, self.path.name, max_bytes=self.MAX_LOCK_BYTES,
            )
        except ToolError:
            return False
        return self._owner_alive(raw)

    @staticmethod
    def _owner_alive(raw: bytes) -> bool:
        try:
            data = json.loads(raw)
        except (UnicodeDecodeError, ValueError):
            return False
        if not isinstance(data, dict):
            return False
        pid, start = data.get("pid"), data.get("process_start_time")
        if type(pid) is not int or pid <= 0 or not isinstance(start, str) or not start:
            return False
        return is_pid_alive(pid, start)

    def acquire(self) -> bool:
        """Take the lock; return True when a stale lock was recovered."""
        if self._guard is not None:
            raise CycleBusy("simple workspace lock already held")
        # Shared flock closes the gap between checking the other profile and
        # publishing our own marker. No registry claim, ledger or token is made.
        with ExitStack() as guard:
            registry = CycleRegistry(self.workspace, state_dir=self.state_dir)
            guard.enter_context(registry.guard_artifact_write())
            recovered = self._acquire_marker()
            self._guard = guard.pop_all()
            return recovered

    def _acquire_marker(self) -> bool:
        own_start = process_start_time(os.getpid())
        if not own_start:
            # Without a verifiable start time another process could mistake this
            # live lock for stale; refuse instead of risking a second writer.
            raise CycleProtocolError("cannot establish process start time for the workspace lock")
        self.state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        payload = (json.dumps({
            "pid": os.getpid(),
            "process_start_time": own_start,
            "cycle": self.cycle_id,
            "created_at": utc_now_iso(),
        }, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        recovered = False
        for _ in range(8):
            try:
                raw, digest, _ = safe_open_read_bytes(
                    self.state_dir, self.path.name, max_bytes=self.MAX_LOCK_BYTES,
                )
            except ToolError as exc:
                if not isinstance(exc.__cause__, FileNotFoundError):
                    raise
                try:
                    receipt = atomic_write_bytes(
                        self.path, payload, workspace=self.state_dir, mode=0o600, expect_missing=True,
                    )
                except ConflictError:
                    continue  # another starter won the exclusive create
                self._digest = receipt.result_sha256
                return recovered
            if self._owner_alive(raw):
                raise CycleBusy(f"workspace lock busy for {self.folder_token}")
            try:
                removed = safe_unlink(self.state_dir, self.path.name, expected_sha256=digest)
            except ConflictError:
                continue  # lock changed while we were deciding it was stale
            if removed:
                recovered = True
        raise CycleBusy(f"workspace lock is contended for {self.folder_token}")

    def release(self) -> bool:
        """Remove only our own unchanged lock; safe to call repeatedly."""
        guard, self._guard = self._guard, None
        if guard is None:
            return False
        with guard:
            digest, self._digest = self._digest, None
            if digest is None:
                return False
            try:
                return safe_unlink(self.state_dir, self.path.name, expected_sha256=digest)
            except (ConflictError, ToolError, OSError):
                return False


class SimpleWriteJournal:
    """No-op write journal for the `simple` profile.

    The atomic writer still receives a transaction (compare-and-swap, durable
    publication and checkpoint callbacks), but no `writes.jsonl`/version blobs
    are stored: rewind and rollback are `advanced`-profile features.
    """

    def __init__(self) -> None:
        self._seq = 0

    @property
    def records(self) -> tuple:
        return ()

    @property
    def revision(self) -> str:
        return "unversioned"

    @contextmanager
    def transaction(self, rel: str, before: bytes | None, before_mode: int | None,
                    after: bytes, after_mode: int, before_identity: Any, *, step: int,
                    checkpoint_cb=None):
        self._seq += 1
        seq = self._seq
        if checkpoint_cb:
            checkpoint_cb("before_write", seq)
        yield
        if checkpoint_cb:
            checkpoint_cb("after_write", seq)

    def resume_warnings(self) -> list[str]:
        return []

    def recover(self, workspace: Path) -> None:
        return None

    def collect_orphans(self) -> int:
        return 0


@dataclass(frozen=True)
class StepSnapshot:
    snapshot_id: str
    step: int
    created_at: float


class SimpleCycleHistory:
    """Per-step workspace snapshots for the `simple` cycle profile (`S133-13`).

    Unlike the `advanced` profile there is no cycle registry or event ledger
    dependency: every step stores a verified snapshot, and `undo`/`redo` move one
    step through that append-only list. Session state is a single JSON index
    written atomically. A dirty workspace is never overwritten silently.
    """

    INDEX_VERSION = 1

    def __init__(self, root: Path, workspace: Path) -> None:
        self.root = Path(os.path.abspath(root))
        self.workspace = Path(os.path.abspath(workspace))
        self._project = folder_token_for(self.workspace)
        self._index_hash: str | None = None
        if self.root.resolve() != self.root:
            raise CycleProtocolError("simple cycle history must not contain symlinks")
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        self._entries: list[StepSnapshot] = []
        self._cursor = 0
        self._next_id = 1
        self._load()

    @property
    def entries(self) -> tuple[StepSnapshot, ...]:
        return tuple(self._entries)

    @property
    def cursor(self) -> int:
        return self._cursor

    @property
    def index_path(self) -> Path:
        return self.root / "index.json"

    def status(self) -> dict[str, Any]:
        return {
            "profile": "simple",
            "entries": len(self._entries),
            "cursor": self._cursor,
            "step": self._entries[self._cursor].step if self._entries else None,
            "can_undo": self._cursor > 0,
            "can_redo": self._cursor < len(self._entries) - 1,
        }

    def _load(self) -> None:
        if self.index_path.is_symlink():
            raise CycleProtocolError("simple cycle state must not be a symlink")
        if not self.index_path.is_file():
            return
        try:
            data, self._index_hash, _ = safe_open_read_bytes(self.root, self.index_path.name)
            raw = json.loads(data)
        except (OSError, ValueError, ToolError) as exc:
            raise CycleProtocolError("invalid simple cycle state") from exc
        if not isinstance(raw, dict) or raw.get("v") != self.INDEX_VERSION:
            raise CycleProtocolError("invalid simple cycle state")
        if raw.get("project") != self._project:
            raise CycleProtocolError("simple cycle history belongs to a different or unverified project")
        rows = raw.get("entries")
        if not isinstance(rows, list):
            raise CycleProtocolError("invalid simple cycle state")
        entries: list[StepSnapshot] = []
        for row in rows:
            if not isinstance(row, dict):
                raise CycleProtocolError("invalid simple cycle state")
            snapshot_id, step, created_at = row.get("id"), row.get("step"), row.get("created_at")
            if (not isinstance(snapshot_id, str) or not _cycle_id_component(snapshot_id)
                    or type(step) is not int or step < 0
                    or not isinstance(created_at, int | float)):
                raise CycleProtocolError("invalid simple cycle state")
            entries.append(StepSnapshot(snapshot_id, step, float(created_at)))
        cursor = raw.get("cursor", len(entries) - 1 if entries else 0)
        if type(cursor) is not int or not 0 <= cursor < max(1, len(entries)):
            raise CycleProtocolError("invalid simple cycle state")
        self._entries = entries
        self._cursor = cursor
        next_id = raw.get("next_id")
        if type(next_id) is not int or next_id < 1:
            next_id = len(entries) + 1
        self._next_id = max(next_id, len(entries) + 1)

    def _save(self) -> None:
        payload = json.dumps({
            "v": self.INDEX_VERSION,
            "project": self._project,
            "cursor": self._cursor,
            "next_id": self._next_id,
            "entries": [
                {"id": entry.snapshot_id, "step": entry.step, "created_at": entry.created_at}
                for entry in self._entries
            ],
        }, ensure_ascii=False, indent=2) + "\n"
        receipt = atomic_write_bytes(
            self.index_path, payload.encode("utf-8"), workspace=self.root, mode=0o600,
            expected_base_sha256=self._index_hash, expect_missing=self._index_hash is None,
        )
        self._index_hash = receipt.result_sha256

    @contextmanager
    def _update(self):
        """Publish the new index or restore the last committed in-memory state."""
        previous = self._entries, self._cursor, self._next_id
        try:
            yield
            self._save()
        except BaseException:
            self._entries, self._cursor, self._next_id = previous
            raise

    def capture(self, step: int) -> StepSnapshot | None:
        """Snapshot the workspace after `step`; returns `None` when that step is already stored.

        Raises on failure: callers decide whether a snapshot failure ends the run
        (the simple profile is best effort and must keep the step alive).
        """
        from .snapshot import create_snapshot

        if type(step) is not int or step < 0:
            raise ValueError("invalid step for a workspace snapshot")
        if self._entries and self._cursor == len(self._entries) - 1 and self._entries[-1].step == step:
            return None
        # Never reuse an orphaned manifest after a failed index write.
        next_id = self._next_id
        while True:
            snapshot_id = f"snap-{next_id:06d}"
            entry_dir = self.root / "entries" / snapshot_id
            if not entry_dir.exists() and not entry_dir.is_symlink():
                break
            next_id += 1
        manifest = create_snapshot(self.workspace, entry_dir, snapshot_id,
                                   read_only=False, update_gitignore=False,
                                   exclude_paths=(self.root,))
        if manifest.cycle_id != snapshot_id:
            raise CycleProtocolError("simple snapshot ID mismatch")
        entry = StepSnapshot(snapshot_id, step, float(manifest.created_at))
        with self._update():
            # A successfully published branch, and only that branch, drops redo.
            self._entries = [*self._entries[: self._cursor + 1], entry]
            self._next_id = next_id + 1
            self._cursor = len(self._entries) - 1
        return entry

    def _manifest(self, entry: StepSnapshot):
        from .snapshot import load_snapshot_manifest

        return load_snapshot_manifest(self.root / "entries" / entry.snapshot_id, cycle_id=entry.snapshot_id)

    def _assert_clean(self, entry: StepSnapshot, *, action: str) -> None:
        from .snapshot import scan_workspace

        expected = {item.path: (item.sha256, item.mode) for item in self._manifest(entry).files}
        actual = scan_workspace(self.workspace, exclude_paths=(self.root,), with_modes=True)
        if actual == expected:
            return
        changed = sorted(set(actual) ^ set(expected) | {
            path for path in set(actual) & set(expected) if actual[path] != expected[path]
        })
        conflict = UndoConflict if action == "undo" else RedoConflict
        raise conflict(
            f"{action}: рабочая папка изменилась после шага {entry.step}; "
            f"откат не выполнен (изменено: {', '.join(changed[:5])})"
        )

    def _restore(self, target_index: int, *, action: str) -> tuple[list[str], list[str]]:
        from .snapshot import restore_snapshot

        if not 0 <= target_index < len(self._entries):
            raise IndexError("simple snapshot index out of range")
        current = self._entries[self._cursor]
        target = self._entries[target_index]
        self._assert_clean(current, action=action)
        current_manifest = self._manifest(current)
        target_manifest = self._manifest(target)
        def commit_cursor() -> None:
            with self._update():
                self._cursor = target_index

        return restore_snapshot(
            self.workspace, self.root / "entries" / target.snapshot_id, target_manifest, current_manifest,
            current_dir=self.root / "entries" / current.snapshot_id, commit=commit_cursor,
        )

    def undo(self) -> tuple[list[str], list[str]]:
        if self._cursor <= 0:
            raise UndoUnavailable("undo_unavailable: нет предыдущего шага для отката")
        return self._restore(self._cursor - 1, action="undo")

    def redo(self) -> tuple[list[str], list[str]]:
        if self._cursor >= len(self._entries) - 1:
            raise RedoUnavailable("redo_unavailable: нет следующего шага для повтора")
        return self._restore(self._cursor + 1, action="redo")
