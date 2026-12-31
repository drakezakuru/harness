"""Durable before/after evidence captured inside the workspace's atomic writer."""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import stat
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from .atomic_write import (
    FileIdentity,
    _check_regular_stat,
    _open_dir_chain,
    assert_disk_space,
    atomic_write_bytes,
    file_identity,
    safe_open_read_bytes,
    sha256_bytes,
)
from .port import ToolError
from .safety import contains_secret
from .secret_paths import assert_write_path_allowed
from .snapshot import (
    MAX_BINARY_SNAPSHOT_BYTES,
    SandboxGuaranteeError,
    assert_metadata_outside_workspace,
    check_os_sandbox_or_refuse,
    enforce_sandbox_guarantee,
    ensure_private_metadata_perms,
    is_binary_bytes,
)

MAX_VERSION_BYTES = 10 * 1024 * 1024
MAX_BINARY_EDIT_BYTES = MAX_BINARY_SNAPSHOT_BYTES
MAX_STORE_BYTES = 256 * 1024 * 1024
MAX_STORE_BLOBS = 2048
MAX_JOURNAL_BYTES = 4 * 1024 * 1024
MAX_WRITE_ROWS = 4096
_DIGEST = re.compile(r"[0-9a-f]{64}")
_BLOB = re.compile(r"([0-9a-f]{64})\.blob")
_TEMP = re.compile(r"\.[0-9a-f]{64}\.blob\.[0-9]+\.[0-9a-f]{8}\.tmp")


def validate_edit_target(
    workspace: Path,
    rel_path: str,
    *,
    content: bytes | None = None,
    max_binary_bytes: int = MAX_BINARY_EDIT_BYTES,
) -> None:
    """Fail-closed edit preflight (H08-S05-10).

    Refuses symlinks (any path component or leaf), directories, non-regular files,
    and binary files (existing or incoming) exceeding `max_binary_bytes` that cannot
    be rolled back byte-for-byte.
    """
    _valid_path(rel_path)
    ws = Path(workspace).resolve(strict=True)
    rel = Path(rel_path)
    cur = ws
    for idx, part in enumerate(rel.parts):
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            break
        if stat.S_ISLNK(st.st_mode):
            raise ToolError(f"refusing to edit symlink: {rel_path}")
        is_leaf = idx == len(rel.parts) - 1
        if is_leaf:
            if stat.S_ISDIR(st.st_mode):
                raise ToolError(f"refusing to edit directory: {rel_path}")
            if not stat.S_ISREG(st.st_mode):
                raise ToolError(f"refusing to edit non-regular file: {rel_path}")
            raw, _, _ = safe_open_read_bytes(ws, rel_path, max_bytes=MAX_VERSION_BYTES)
            if is_binary_bytes(raw) and len(raw) > max_binary_bytes:
                raise ToolError(
                    f"refusing to edit binary file exceeding rollback size limit ({len(raw)} > {max_binary_bytes}): {rel_path}"
                )
        elif not stat.S_ISDIR(st.st_mode):
            raise ToolError(f"refusing to traverse non-directory component: {rel_path}")

    if content is not None and is_binary_bytes(content) and len(content) > max_binary_bytes:
        raise ToolError(
            f"refusing to write binary content exceeding rollback size limit ({len(content)} > {max_binary_bytes}): {rel_path}"
        )


def _utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


@dataclass(frozen=True)
class WriteRecord:
    write_seq: int
    rel_path: str
    phase: Literal["before", "after", "aborted"]
    step: int
    ts: str
    before_sha256: str | None = None
    after_sha256: str | None = None
    versioned: bool = False
    before_mode: int | None = None
    after_mode: int | None = None
    before_identity: tuple[int, int, int] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _valid_path(rel: str) -> None:
    from .rollback import validate_cycle_relpath

    validate_cycle_relpath(rel)
    assert_write_path_allowed(rel)
    if contains_secret(rel) or len(os.fsencode(rel)) > 4096:
        raise ToolError("path cannot be stored in the write journal")


def _read_rows(root: Path, name: str) -> tuple[list[WriteRecord], str | None]:
    try:
        raw, digest, _ = safe_open_read_bytes(root, name, max_bytes=MAX_JOURNAL_BYTES)
    except ToolError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            return [], None
        raise
    rows: list[WriteRecord] = []
    pending: dict[int, WriteRecord] = {}
    latest = 0
    try:
        if (raw and not raw.endswith(b"\n")) or len(raw.splitlines()) > MAX_WRITE_ROWS:
            raise ValueError
        for line in raw.splitlines():
            obj = json.loads(line)
            identity = obj.get("before_identity")
            if identity is not None:
                if len(identity) != 3 or any(type(n) is not int or n < 0 for n in identity):
                    raise ValueError
                obj["before_identity"] = tuple(identity)
            record = WriteRecord(**obj)
            _valid_path(record.rel_path)
            if (type(record.write_seq) is not int or not 1 <= record.write_seq <= 2147483647
                    or type(record.step) is not int or record.step < 0 or type(record.versioned) is not bool):
                raise ValueError
            for sha, mode in ((record.before_sha256, record.before_mode), (record.after_sha256, record.after_mode)):
                if sha is not None and (not isinstance(sha, str) or not _DIGEST.fullmatch(sha)):
                    raise ValueError
                if mode is not None and (type(mode) is not int or not 0 <= mode <= 0o777):
                    raise ValueError
                if record.versioned and ((sha is None) != (mode is None)):
                    raise ValueError
            if record.phase == "before" and record.write_seq == latest + 1:
                latest = record.write_seq
                pending[latest] = record
            elif record.phase in {"after", "aborted"}:
                before = pending.pop(record.write_seq)
                if (before.rel_path, before.step, before.versioned) != (record.rel_path, record.step, record.versioned):
                    raise ValueError
                if before.versioned and before.after_sha256 != record.after_sha256:
                    raise ValueError
            else:
                raise ValueError
            rows.append(record)
    except (AttributeError, KeyError, TypeError, ValueError, ToolError) as exc:
        raise ToolError("invalid or interrupted write journal metadata") from exc
    return rows, digest


def read_version_blob(cycle_dir: Path, digest: str) -> bytes:
    if not _DIGEST.fullmatch(digest):
        raise ToolError("invalid write version ID")
    raw, actual, _ = safe_open_read_bytes(cycle_dir, f"versions/{digest}.blob", max_bytes=MAX_VERSION_BYTES)
    if actual != digest:
        raise ToolError("write version integrity mismatch")
    return raw


class WriteJournal:
    """Version blobs live in the cycle; a sidecar keeps authoritative rows in private host state.

    The project-facing writes.jsonl is a diagnostic mirror, not a grant to rewrite files.
    Rows are logically append-only; publishing a complete new image avoids torn appends.
    """

    def __init__(self, journal_dir: Path, *, authority: tuple[Path, str] | None = None,
                 max_bytes: int = MAX_STORE_BYTES, max_blobs: int = MAX_STORE_BLOBS,
                 max_binary_bytes: int = MAX_BINARY_EDIT_BYTES,
                 workspace: Path | None = None,
                 require_outside_workspace: bool = False,
                 sandbox_probe: Callable[[], bool] | None = None) -> None:
        self.journal_dir = Path(journal_dir)
        self.path = self.journal_dir / "writes.jsonl"
        self.authority = authority
        self._root, self._name = authority or (self.journal_dir, self.path.name)
        if sandbox_probe is not None:
            check_os_sandbox_or_refuse(sandbox_probe, rollback_guaranteed=True, require_sandbox=True)
        if require_outside_workspace:
            if workspace is None:
                raise ToolError("workspace is required when require_outside_workspace=True")
            assert_metadata_outside_workspace(self._root, workspace)
        self._lock = threading.Lock()
        self._max_bytes, self._max_blobs = max_bytes, max_blobs
        self._max_binary_bytes = max_binary_bytes
        self._records, self._digest = _read_rows(self._root, self._name)
        self._next_seq = max((r.write_seq for r in self._records), default=0) + 1

    @property
    def records(self) -> tuple[WriteRecord, ...]:
        return tuple(self._records)

    @property
    def revision(self) -> str | None:
        return self._digest

    @staticmethod
    def _line(rec: WriteRecord) -> bytes:
        return (json.dumps(rec.to_dict(), ensure_ascii=True, separators=(",", ":")) + "\n").encode()

    def _payload(self, *additional: WriteRecord) -> bytes:
        if len(self._records) + len(additional) > MAX_WRITE_ROWS:
            raise ToolError("write journal row quota exceeded")
        data = b"".join(map(self._line, (*self._records, *additional)))
        if len(data) > MAX_JOURNAL_BYTES:
            raise ToolError("write journal metadata quota exceeded")
        return data

    def _append(self, rec: WriteRecord) -> None:
        self._root.mkdir(parents=True, exist_ok=True, mode=0o700)
        ensure_private_metadata_perms(self._root)
        data = self._payload(rec)
        assert_disk_space(self._root, len(data), inodes=1)
        atomic_write_bytes(Path(self._name), data, workspace=self._root, mode=0o600,
                           expected_base_sha256=self._digest, expect_missing=self._digest is None)
        ensure_private_metadata_perms(self._root / self._name)
        self._digest = sha256_bytes(data)
        self._records.append(rec)
        if self.authority is not None:
            # Mirror the evidence after its authoritative commit. A crash or ENOSPC
            # here cannot make an uncommitted write look committed to rewind.
            atomic_write_bytes(Path(self.path.name), data, workspace=self.journal_dir, mode=0o600)

    @contextmanager
    def _versions(self, *, create: bool = False) -> Iterator[tuple[int, int] | None]:
        try:
            fd, dev = _open_dir_chain(self.journal_dir, ("versions",), create_parents=create)
        except ToolError as exc:
            if not create and isinstance(exc.__cause__, FileNotFoundError):
                yield None
                return
            raise
        try:
            yield fd, dev
        finally:
            os.close(fd)

    def _save_versions(self, versions: dict[str, bytes]) -> None:
        self.journal_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Check both quotas before publishing any new blob or changing the workspace.
        with self._versions() as root:
            present: dict[str, int] = {}
            if root is not None:
                fd, dev = root
                for name in os.listdir(fd):
                    match = _BLOB.fullmatch(name)
                    if not match:
                        continue
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    _check_regular_stat(info, dev)
                    present[match[1]] = info.st_size
            missing = {digest: raw for digest, raw in versions.items() if digest not in present}
            if len(present) + len(missing) > self._max_blobs:
                raise ToolError("write version blob quota exceeded")
            if sum(present.values()) + sum(map(len, missing.values())) > self._max_bytes:
                raise ToolError("write version byte quota exceeded")
            assert_disk_space(self.journal_dir, sum(map(len, missing.values())),
                              inodes=len(missing) + (root is None))
        for digest in versions.keys() - missing.keys():
            read_version_blob(self.journal_dir, digest)
        if missing:
            with self._versions(create=True):
                pass
        for digest, raw in missing.items():
            atomic_write_bytes(Path(f"versions/{digest}.blob"), raw, workspace=self.journal_dir,
                               mode=0o600, expect_missing=True)

    @contextmanager
    def _persist_transaction(self) -> Iterator[None]:
        # Journal I/O is fatal to the attempt, unlike a rejected workspace edit.
        try:
            yield
        except (OSError, ToolError, ValueError) as exc:
            raise RuntimeError("write journal unavailable") from exc

    @contextmanager
    def transaction(self, rel: str, before: bytes | None, before_mode: int | None, after: bytes,
                    after_mode: int, before_identity: FileIdentity | None, *, step: int,
                    checkpoint_cb: Callable[[str, int], None] | None = None) -> Iterator[None]:
        _valid_path(rel)
        for raw in (before, after):
            if raw is not None and is_binary_bytes(raw) and len(raw) > self._max_binary_bytes:
                raise ToolError(
                    f"refusing to write binary file exceeding rollback size limit ({len(raw)} > {self._max_binary_bytes}): {rel}"
                )
            if raw is not None and (len(raw) > MAX_VERSION_BYTES or contains_secret(raw.decode("utf-8", "replace"))):
                raise ToolError("write version exceeds quota or contains a recognized secret")
        base = sha256_bytes(before) if before is not None else None
        result = sha256_bytes(after)
        with self._lock:
            if any(row.rel_path == rel for row in self._unpaired()):
                raise ToolError("unresolved interrupted write for target path")
            seq = self._next_seq
            details = dict(write_seq=seq, rel_path=rel, step=step, ts=_utc_now(), versioned=True,
                           before_sha256=base, after_sha256=result,
                           before_mode=before_mode & 0o777 if before_mode is not None else None,
                           after_mode=after_mode & 0o777, before_identity=before_identity)
            intent = WriteRecord(phase="before", **details)
            done = WriteRecord(phase="after", **details)
            with self._persist_transaction():
                payload = self._payload(intent, done)
                self._root.mkdir(parents=True, exist_ok=True, mode=0o700)
                assert_disk_space(self._root, 2 * len(payload), inodes=2)
                versions = {result: after}
                if before is not None and base is not None:
                    versions[base] = before
                self._save_versions(versions)
                self._append(intent)
            self._next_seq += 1
            if checkpoint_cb:
                checkpoint_cb("before_write", seq)
            yield
            with self._persist_transaction():
                self._append(done)
        if checkpoint_cb:
            checkpoint_cb("after_write", seq)

    def collect_orphans(self) -> int:
        """Remove only writer-owned unreferenced blobs/temps, never a pending write's data."""
        with self._lock, self._versions() as root:
            if root is None:
                return 0
            fd, dev = root
            refs = {sha for row in self._records if row.versioned for sha in (row.before_sha256, row.after_sha256)}
            removed = 0
            for name in os.listdir(fd):
                match = _BLOB.fullmatch(name)
                if (match and match[1] not in refs) or _TEMP.fullmatch(name):
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode) and info.st_dev == dev and info.st_nlink == 1:
                        os.unlink(name, dir_fd=fd)
                        removed += 1
            if removed:
                os.fsync(fd)
            return removed

    def _unpaired(self) -> list[WriteRecord]:
        ended = {r.write_seq for r in self._records if r.phase != "before"}
        return [r for r in self._records if r.phase == "before" and r.write_seq not in ended]

    def recover(self, workspace: Path) -> None:
        """Resolve a pending intent only when the original bytes are still present.

        A postimage digest alone does not prove this writer published it. If a crash
        occurred after publication but before durable completion, keep it interrupted.
        """
        with self._lock:
            for row in self._unpaired():
                if not row.versioned:
                    continue
                try:
                    _, current, info = safe_open_read_bytes(workspace, row.rel_path, max_bytes=MAX_VERSION_BYTES)
                    mode = stat.S_IMODE(info.st_mode) & 0o777
                    identity = file_identity(info)
                except ToolError as exc:
                    if not isinstance(exc.__cause__, FileNotFoundError):
                        continue
                    current, mode, identity = None, None, None
                if (current, mode, identity) != (row.before_sha256, row.before_mode, row.before_identity):
                    continue
                if current is not None:
                    read_version_blob(self.journal_dir, current)
                self._append(WriteRecord(**{**row.to_dict(), "phase": "aborted", "ts": _utc_now()}))

    # Legacy hash-only producers remain readable for diagnostics, but never grant rewind.
    def record_before(self, rel_path: str, *, before_sha256: str | None, step: int) -> WriteRecord:
        _valid_path(rel_path)
        with self._lock:
            rec = WriteRecord(self._next_seq, rel_path, "before", step, _utc_now(), before_sha256=before_sha256)
            self._append(rec)
            self._next_seq += 1
            return rec

    def record_after(self, write_seq: int, rel_path: str, *, after_sha256: str | None, step: int) -> WriteRecord:
        _valid_path(rel_path)
        with self._lock:
            rec = WriteRecord(write_seq, rel_path, "after", step, _utc_now(), after_sha256=after_sha256)
            self._append(rec)
            return rec

    def unpaired_writes(self) -> list[WriteRecord]:
        with self._lock:
            return self._unpaired()

    def resume_warnings(self) -> list[str]:
        return [f"interrupted write detected for {r.rel_path} at write_seq={r.write_seq} (step={r.step})"
                for r in self.unpaired_writes()]


class WriteHook:
    def __init__(self, journal: WriteJournal, workspace: Path,
                 checkpoint_cb: Callable[[str, int], None] | None = None,
                 *, max_binary_bytes: int | None = None,
                 sandbox_probe: Callable[[], bool] | None = None) -> None:
        self.journal = journal
        self.workspace = Path(workspace)
        self.checkpoint_cb = checkpoint_cb
        self.max_binary_bytes = journal._max_binary_bytes if max_binary_bytes is None else max_binary_bytes
        self.sandbox_probe = sandbox_probe

    def execute_write(self, rel_path: str, content: bytes, *, step: int) -> int:
        if self.sandbox_probe is not None:
            check_os_sandbox_or_refuse(self.sandbox_probe, rollback_guaranteed=True, require_sandbox=True)
        validate_edit_target(
            self.workspace,
            rel_path,
            content=content,
            max_binary_bytes=self.max_binary_bytes,
        )
        write_seq = 0

        def checkpoint(phase: str, seq: int) -> None:
            nonlocal write_seq
            write_seq = seq
            if self.checkpoint_cb:
                self.checkpoint_cb(phase, seq)

        atomic_write_bytes(Path(rel_path), content, workspace=self.workspace, create_parents=True,
                           transaction=lambda *args: self.journal.transaction(*args, step=step, checkpoint_cb=checkpoint))
        return write_seq
