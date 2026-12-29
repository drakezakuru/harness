"""Safe private session-journal reader and explicit export-output guard.

The module is deliberately small, stdlib-only and shared by the local CLI export,
`review session` and the server export output branch.  It provides:

* strict `SESSION_ID.fullmatch` plus secret/VCS path policy validation;
* no-follow directory/file traversal with private owner/mode checks and
  `O_NONBLOCK` leaf opens (FIFO/socket/symlink/directory paths fail typed, never block);
* an LF-only streaming journal decoder with absolute 1-based physical line numbers,
  separate UTF-8 replacement accounting and exact skipped-row counts;
* source-identity/digest metadata with a captured ``changed_during_read`` flag (best
  effort comparison of the pinned descriptors and path re-stat, not a global watcher);
* atomic replacement of explicit export files with forced ``0600`` mode, no-follow
  parent/target checks, hardlink/symlink/non-regular/owner checks, protected-source
  overlap rejection and descriptor-parent verification before publication.

Damaged journal line bodies are never retained or rendered; error messages are static
(codes/reasons) and never include source contents, secrets or user paths.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import stat
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Sequence

from .observability import agent_summaries
from .port import ToolError
from .secret_paths import is_secret_path, is_vcs_or_config_path
from .session import SESSION_ID, SessionError

__all__ = [
    "InvalidSessionID",
    "SessionExportGuardError",
    "SessionNotFound",
    "SessionReviewRead",
    "SourceChangedDuringRead",
    "SourceIdentity",
    "JournalReadResult",
    "UnsafeExportOutput",
    "UnsafeSessionSource",
    "check_export_output",
    "identity_key",
    "list_private_session_ids",
    "parse_journal_stream",
    "read_session_for_review",
    "read_session_journal",
    "read_session_journal_legacy",
    "safe_write_export_text",
    "select_newest_private_session",
    "validate_session_id",
]

_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
_READ_FILE_FLAGS = (
    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
)
_WRITE_TMP_FLAGS = (
    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
)
_JOURNAL_NAME = "session.jsonl"
_CHECKPOINT_NAME = "checkpoint.json"
_CANCEL_MARKER = ".cancelled"
_CHUNK_SIZE = 65536
_OUTPUT_MODE = 0o600


class SessionExportGuardError(ToolError, SessionError):
    """Typed refusal for safe session reads and explicit export output.

    Subclasses both ``ToolError`` and ``SessionError`` so legacy CLI callers keep
    returning exit code 2 without exception escape, while new callers can inspect
    ``code``/``reason``.  ``str(exc)`` is always a static safe message.
    """

    code = "session_export_guard"
    default_message = "session export refused"

    def __init__(self, message: str | None = None, *, code: str | None = None, reason: str | None = None) -> None:
        self.code = code or self.code
        self.reason = reason or self.code
        super().__init__(message or self.default_message)


class InvalidSessionID(SessionExportGuardError):
    code = "invalid_session_id"
    default_message = "недопустимый id сессии"


class SessionNotFound(SessionExportGuardError):
    code = "session_not_found"
    default_message = "сессия не найдена"


class UnsafeSessionSource(SessionExportGuardError):
    code = "unsafe_session_source"
    default_message = "небезопасный источник сессии"


class SourceChangedDuringRead(SessionExportGuardError):
    code = "source_changed_during_read"
    default_message = "источник сессии изменён во время чтения"


class UnsafeExportOutput(SessionExportGuardError):
    code = "unsafe_output_path"
    default_message = "небезопасный путь вывода"


@dataclass(frozen=True)
class SourceIdentity:
    """Pre-read/post-read stat identity and access time of a source or target file."""

    st_dev: int
    st_ino: int
    st_uid: int
    st_mode: int
    st_nlink: int
    st_size: int
    st_atime: float
    st_atime_ns: int
    st_mtime_ns: int
    st_ctime_ns: int

    @classmethod
    def from_stat(cls, st: os.stat_result) -> "SourceIdentity":
        return cls(
            st_dev=st.st_dev,
            st_ino=st.st_ino,
            st_uid=st.st_uid,
            st_mode=st.st_mode,
            st_nlink=st.st_nlink,
            st_size=st.st_size,
            st_atime=st.st_atime,
            st_atime_ns=st.st_atime_ns,
            st_mtime_ns=st.st_mtime_ns,
            st_ctime_ns=st.st_ctime_ns,
        )


def identity_key(identity: SourceIdentity | os.stat_result) -> tuple[int, int]:
    """Stable physical identity (device, inode) for descriptor/path comparisons."""
    return int(identity.st_dev), int(identity.st_ino)


def _stat_key(st: os.stat_result | SourceIdentity) -> tuple[int, int, int, int, int, int, int, int]:
    return (
        int(st.st_dev),
        int(st.st_ino),
        int(st.st_uid),
        int(st.st_mode),
        int(st.st_nlink),
        int(st.st_size),
        int(st.st_mtime_ns),
        int(st.st_ctime_ns),
    )


@dataclass(frozen=True)
class ParsedJournal:
    """Result of the shared LF-only journal decoder (double-quote quotes are not special)."""

    records: list[dict[str, Any]]
    skipped_lines: int
    blank_lines: int
    physical_lines: int
    utf8_replaced_lines: int
    record_seqs: tuple[int, ...]
    skipped_seqs: tuple[int, ...]
    utf8_replaced_seqs: tuple[int, ...]
    bytes_read: int
    sha256: str


@dataclass(frozen=True)
class JournalReadResult:
    """Safe journal read result with parser counts and source-read evidence.

    ``record_seqs`` and ``skipped_seqs`` are absolute 1-based physical LF line
    numbers (the trailing empty fragment after a final LF is not a line).
    ``utf8_replaced_lines`` counts physical lines whose strict UTF-8 decode failed
    and therefore used replacement decoding; it is independent from ``skipped_lines``
    and from literal U+FFFD characters that were valid UTF-8 in the source.
    """

    session_id: str
    records: list[dict[str, Any]]
    skipped_lines: int
    blank_lines: int
    physical_lines: int
    utf8_replaced_lines: int
    record_seqs: tuple[int, ...]
    skipped_seqs: tuple[int, ...]
    utf8_replaced_seqs: tuple[int, ...]
    bytes_read: int
    sha256: str
    source_identity: SourceIdentity
    post_read_identity: SourceIdentity
    path_identity: SourceIdentity | None
    session_dir_identity: SourceIdentity
    changed_during_read: bool = False

    @property
    def valid_records(self) -> int:
        return len(self.records)


@dataclass(frozen=True)
class SessionReviewRead:
    """Journal result plus review state and optional private metadata."""

    journal: JournalReadResult
    state: dict[str, Any]
    checkpoint: dict[str, Any] | None = None
    cancel_marker: dict[str, Any] | None = None
    checkpoint_identity: SourceIdentity | None = None
    cancel_identity: SourceIdentity | None = None


class _JournalParser:
    """Incremental raw-byte LF-line parser shared by safe and legacy readers."""

    def __init__(self) -> None:
        self._hasher = hashlib.sha256()
        self._bytes = 0
        self._buffer = bytearray()
        self._physical = 0
        self._skipped = 0
        self._blank = 0
        self._utf8 = 0
        self._records: list[dict[str, Any]] = []
        self._record_seqs: list[int] = []
        self._skipped_seqs: list[int] = []
        self._utf8_seqs: list[int] = []

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        self._hasher.update(chunk)
        self._bytes += len(chunk)
        self._buffer.extend(chunk)
        start = 0
        while True:
            index = self._buffer.find(b"\n", start)
            if index < 0:
                break
            raw = bytes(self._buffer[start:index])
            start = index + 1
            self._consume(raw)
        if start:
            del self._buffer[:start]

    def _consume(self, raw: bytes) -> None:
        self._physical += 1
        seq = self._physical
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            self._utf8 += 1
            self._utf8_seqs.append(seq)
            text = raw.decode("utf-8", errors="replace")
        stripped = text.strip()
        if not stripped:
            self._blank += 1
            return
        try:
            obj = json.loads(stripped)
        except ValueError:
            self._skipped += 1
            self._skipped_seqs.append(seq)
            return
        if not isinstance(obj, dict):
            self._skipped += 1
            self._skipped_seqs.append(seq)
            return
        self._records.append(obj)
        self._record_seqs.append(seq)

    def finish(self) -> ParsedJournal:
        if self._buffer:
            raw = bytes(self._buffer)
            self._buffer.clear()
            self._consume(raw)
        return ParsedJournal(
            records=self._records,
            skipped_lines=self._skipped,
            blank_lines=self._blank,
            physical_lines=self._physical,
            utf8_replaced_lines=self._utf8,
            record_seqs=tuple(self._record_seqs),
            skipped_seqs=tuple(self._skipped_seqs),
            utf8_replaced_seqs=tuple(self._utf8_seqs),
            bytes_read=self._bytes,
            sha256=self._hasher.hexdigest(),
        )


def parse_journal_stream(stream: Any, *, chunk_size: int = _CHUNK_SIZE) -> ParsedJournal:
    """Decode a binary stream with raw-byte LF physical boundaries (never ``splitlines``)."""
    parser = _JournalParser()
    while True:
        chunk = stream.read(chunk_size)
        if not chunk:
            break
        parser.feed(chunk)
    return parser.finish()


def validate_session_id(session_id: Any) -> str:
    """Validate a session id with ``fullmatch`` and strict secret/VCS path policy."""
    if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id):
        raise InvalidSessionID()
    if is_secret_path(session_id) or is_vcs_or_config_path(session_id):
        raise InvalidSessionID()
    return session_id


def _validate_private_dir(st: os.stat_result, *, reason: str) -> None:
    if not stat.S_ISDIR(st.st_mode):
        raise UnsafeSessionSource(reason=f"{reason}_type")
    if st.st_uid != os.geteuid():
        raise UnsafeSessionSource(reason=f"{reason}_uid")
    if (stat.S_IMODE(st.st_mode) & 0o077) != 0:
        raise UnsafeSessionSource(reason=f"{reason}_mode")


def _validate_private_file(st: os.stat_result, dir_st: os.stat_result, *, reason: str) -> None:
    if stat.S_ISLNK(st.st_mode):
        raise UnsafeSessionSource(reason=f"{reason}_symlink")
    if not stat.S_ISREG(st.st_mode):
        raise UnsafeSessionSource(reason=f"{reason}_type")
    if st.st_dev != dir_st.st_dev:
        raise UnsafeSessionSource(reason=f"{reason}_device")
    if st.st_uid != os.geteuid():
        raise UnsafeSessionSource(reason=f"{reason}_uid")
    if (stat.S_IMODE(st.st_mode) & 0o077) != 0:
        raise UnsafeSessionSource(reason=f"{reason}_mode")
    if st.st_nlink != 1:
        raise UnsafeSessionSource(reason=f"{reason}_hardlink")


def _open_absolute_dir(path: Path) -> int:
    try:
        absolute = Path(os.path.abspath(os.fspath(path)))
    except (OSError, ValueError, UnicodeError) as exc:
        raise UnsafeSessionSource(reason="path_open") from exc
    anchor = absolute.anchor or os.sep
    fd = -1
    try:
        fd = os.open(anchor, _DIR_FLAGS)
        for part in absolute.parts[1:]:
            try:
                nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError as exc:
                raise SessionNotFound() from exc
            except (OSError, ValueError, UnicodeError) as exc:
                raise UnsafeSessionSource(reason="path_not_followed") from exc
            os.close(fd)
            fd = nxt
        return fd
    except SessionExportGuardError:
        if fd >= 0:
            os.close(fd)
        raise
    except (OSError, ValueError, UnicodeError) as exc:
        if fd >= 0:
            os.close(fd)
        raise UnsafeSessionSource(reason="path_open") from exc


@contextmanager
def _open_private_session_dir(
    base_dir: Path | str, session_id: str
) -> Iterator[tuple[int, int, os.stat_result, os.stat_result]]:
    sid = validate_session_id(session_id)
    abs_base = Path(os.path.abspath(os.fspath(base_dir)))
    abs_session = abs_base / sid
    if abs_session.name != sid or not abs_session.is_relative_to(abs_base):
        raise UnsafeSessionSource(reason="containment")
    base_fd = -1
    session_fd = -1
    try:
        base_fd = _open_absolute_dir(abs_base)
        base_st = os.fstat(base_fd)
        _validate_private_dir(base_st, reason="base")
        try:
            path_base_st = os.stat(".", dir_fd=base_fd)
        except OSError as exc:
            raise UnsafeSessionSource(reason="base_stat") from exc
        if _stat_key(base_st) != _stat_key(path_base_st):
            raise UnsafeSessionSource(reason="base_changed")
        try:
            session_fd = os.open(sid, _DIR_FLAGS, dir_fd=base_fd)
        except FileNotFoundError as exc:
            raise SessionNotFound() from exc
        except OSError as exc:
            raise UnsafeSessionSource(reason="session_not_followed") from exc
        dir_st = os.fstat(session_fd)
        _validate_private_dir(dir_st, reason="session")
        try:
            path_dir_st = os.stat(sid, dir_fd=base_fd, follow_symlinks=False)
        except OSError as exc:
            raise UnsafeSessionSource(reason="session_stat") from exc
        if _stat_key(dir_st) != _stat_key(path_dir_st):
            raise UnsafeSessionSource(reason="session_changed_open")
        if _stat_key(base_st) != _stat_key(os.fstat(base_fd)):
            raise UnsafeSessionSource(reason="base_changed_open")
        yield base_fd, session_fd, base_st, dir_st
    finally:
        if session_fd >= 0:
            os.close(session_fd)
        if base_fd >= 0:
            os.close(base_fd)


def _read_optional_private_json(
    dir_fd: int, dir_st: os.stat_result, name: str
) -> tuple[dict[str, Any] | None, SourceIdentity | None, bool]:
    try:
        before = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None, None, False
    except OSError as exc:
        raise UnsafeSessionSource(reason="optional_stat") from exc
    _validate_private_file(before, dir_st, reason="optional")
    file_fd = -1
    changed = False
    try:
        try:
            file_fd = os.open(name, _READ_FILE_FLAGS, dir_fd=dir_fd)
        except OSError as exc:
            raise UnsafeSessionSource(reason="optional_open") from exc
        opened = os.fstat(file_fd)
        _validate_private_file(opened, dir_st, reason="optional")
        if _stat_key(before) != _stat_key(opened):
            raise UnsafeSessionSource(reason="optional_changed_open")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(file_fd, _CHUNK_SIZE)
            if not chunk:
                break
            chunks.append(chunk)
        after = os.fstat(file_fd)
        try:
            path_after = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            path_after = None
        if _stat_key(opened) != _stat_key(after) or path_after is None or _stat_key(opened) != _stat_key(path_after):
            changed = True
        raw = b"".join(chunks)
        identity = SourceIdentity.from_stat(opened)
    finally:
        if file_fd >= 0:
            os.close(file_fd)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        parsed = None
    return parsed, identity, changed


def _read_journal_in_dir(
    base_fd: int, session_fd: int, session_id: str, dir_st: os.stat_result
) -> JournalReadResult:
    try:
        before = os.stat(_JOURNAL_NAME, dir_fd=session_fd, follow_symlinks=False)
    except FileNotFoundError as exc:
        raise SessionNotFound() from exc
    except OSError as exc:
        raise UnsafeSessionSource(reason="journal_stat") from exc
    _validate_private_file(before, dir_st, reason="journal")
    file_fd = -1
    try:
        try:
            file_fd = os.open(_JOURNAL_NAME, _READ_FILE_FLAGS, dir_fd=session_fd)
        except FileNotFoundError as exc:
            raise SessionNotFound() from exc
        except OSError as exc:
            raise UnsafeSessionSource(reason="journal_open") from exc
        opened = os.fstat(file_fd)
        _validate_private_file(opened, dir_st, reason="journal")
        if _stat_key(before) != _stat_key(opened):
            raise UnsafeSessionSource(reason="journal_changed_open")
        parser = _JournalParser()
        while True:
            chunk = os.read(file_fd, _CHUNK_SIZE)
            if not chunk:
                break
            parser.feed(chunk)
        parsed = parser.finish()
        after = os.fstat(file_fd)
        try:
            path_after = os.stat(_JOURNAL_NAME, dir_fd=session_fd, follow_symlinks=False)
            path_identity = SourceIdentity.from_stat(path_after)
        except OSError:
            path_after = None
            path_identity = None
        changed = _stat_key(before) != _stat_key(after)
        if path_after is None or _stat_key(before) != _stat_key(path_after):
            changed = True
        try:
            dir_path_after = os.stat(session_id, dir_fd=base_fd, follow_symlinks=False)
            dir_fd_after = os.fstat(session_fd)
            if _stat_key(dir_st) != _stat_key(dir_path_after) or _stat_key(dir_st) != _stat_key(dir_fd_after):
                changed = True
        except OSError:
            changed = True
        return JournalReadResult(
            session_id=session_id,
            records=parsed.records,
            skipped_lines=parsed.skipped_lines,
            blank_lines=parsed.blank_lines,
            physical_lines=parsed.physical_lines,
            utf8_replaced_lines=parsed.utf8_replaced_lines,
            record_seqs=parsed.record_seqs,
            skipped_seqs=parsed.skipped_seqs,
            utf8_replaced_seqs=parsed.utf8_replaced_seqs,
            bytes_read=parsed.bytes_read,
            sha256=parsed.sha256,
            source_identity=SourceIdentity.from_stat(before),
            post_read_identity=SourceIdentity.from_stat(after),
            path_identity=path_identity,
            session_dir_identity=SourceIdentity.from_stat(dir_st),
            changed_during_read=changed,
        )
    finally:
        if file_fd >= 0:
            os.close(file_fd)


def read_session_journal(base_dir: Path | str, session_id: str) -> JournalReadResult:
    """Safely read private ``session.jsonl`` and return records plus parser metadata."""
    sid = validate_session_id(session_id)
    with _open_private_session_dir(base_dir, sid) as (base_fd, session_fd, _base_st, dir_st):
        return _read_journal_in_dir(base_fd, session_fd, sid, dir_st)


def read_session_journal_legacy(base_dir: Path | str, session_id: str) -> ParsedJournal:
    """No-follow/type-safe LF parser for legacy callers that historically accepted loose modes.

    Unlike :func:`read_session_journal`, this keeps the old permissive owner/mode behavior
    needed by `status`/`show` compatibility fixtures, but still refuses symlink traversal,
    FIFO/blocking leaves and non-regular journals before opening or decoding them.
    """
    sid = validate_session_id(session_id)
    abs_base = Path(os.path.abspath(os.fspath(base_dir)))
    abs_session = abs_base / sid
    if abs_session.name != sid or not abs_session.is_relative_to(abs_base):
        raise UnsafeSessionSource(reason="containment")
    base_fd = _open_absolute_dir(abs_base)
    session_fd = -1
    file_fd = -1
    try:
        try:
            session_fd = os.open(sid, _DIR_FLAGS, dir_fd=base_fd)
        except FileNotFoundError as exc:
            raise SessionNotFound() from exc
        except OSError as exc:
            raise UnsafeSessionSource(reason="session_not_followed") from exc
        try:
            before = os.stat(_JOURNAL_NAME, dir_fd=session_fd, follow_symlinks=False)
        except FileNotFoundError as exc:
            raise SessionNotFound() from exc
        except OSError as exc:
            raise UnsafeSessionSource(reason="journal_stat") from exc
        if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode):
            raise UnsafeSessionSource(reason="journal_type")
        try:
            file_fd = os.open(_JOURNAL_NAME, _READ_FILE_FLAGS, dir_fd=session_fd)
        except FileNotFoundError as exc:
            raise SessionNotFound() from exc
        except OSError as exc:
            raise UnsafeSessionSource(reason="journal_open") from exc
        opened = os.fstat(file_fd)
        if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise UnsafeSessionSource(reason="journal_changed_open")
        parser = _JournalParser()
        while True:
            chunk = os.read(file_fd, _CHUNK_SIZE)
            if not chunk:
                break
            parser.feed(chunk)
        return parser.finish()
    finally:
        if file_fd >= 0:
            os.close(file_fd)
        if session_fd >= 0:
            os.close(session_fd)
        os.close(base_fd)


def _build_review_state(
    session_id: str,
    journal: JournalReadResult,
    checkpoint: dict[str, Any] | None,
    marker: dict[str, Any] | None,
    *,
    heartbeat_interval_s: float | None,
    now_ts: float | None,
) -> dict[str, Any]:
    records = journal.records
    summaries = agent_summaries(records)
    root = next((s for s in summaries if s["agent"] == "root"), summaries[0] if summaries else None)
    reports = [r for r in records if r.get("kind") == "report" and r.get("agent") == "root"]
    last_report = reports[-1] if reports else {}
    heartbeats = [r for r in records if r.get("kind") == "progress_heartbeat"]
    last_hb = heartbeats[-1] if heartbeats else {}
    checkpoint = checkpoint or {}
    cancelled = marker is not None
    finished = bool(reports) or bool(checkpoint.get("finished"))
    raw_usd = last_report.get("usd") if "usd" in last_report else checkpoint.get("usd", last_hb.get("usd"))
    usd_val = float(raw_usd) if isinstance(raw_usd, (int, float)) else None
    last_event_ts = last_hb.get("ts") or checkpoint.get("updated_at_ts")
    if finished or cancelled:
        stale = False
        freshness = "terminal"
    elif heartbeat_interval_s is None or not isinstance(last_event_ts, (int, float)):
        stale = False
        freshness = "unknown"
    else:
        cur = time.time() if now_ts is None else now_ts
        stale = (cur - float(last_event_ts)) > (2.0 * float(heartbeat_interval_s))
        freshness = "stale" if stale else "fresh"
    return {
        "session_id": session_id,
        "goal": (root or {}).get("goal") or next((r.get("task") for r in records if r.get("kind") == "start"), ""),
        "phase": (root or {}).get("phase", "unknown"),
        "steps": (root or {}).get("steps") or checkpoint.get("steps", 0),
        "agents_count": len(summaries),
        "usd": usd_val,
        "stop_reason": last_report.get("stop_reason"),
        "partial": last_report.get("partial"),
        "cancelled": cancelled,
        "cancel_reason": (marker or {}).get("reason"),
        "finished": finished,
        "active": (not cancelled) and (not finished),
        "stale": stale,
        "freshness": freshness,
        "skipped_lines": journal.skipped_lines,
    }


def read_session_for_review(
    base_dir: Path | str,
    session_id: str,
    *,
    heartbeat_interval_s: float | None = None,
    now_ts: float | None = None,
) -> SessionReviewRead:
    """Safely read journal, optional checkpoint and cancel marker for review/summary."""
    sid = validate_session_id(session_id)
    with _open_private_session_dir(base_dir, sid) as (base_fd, session_fd, _base_st, dir_st):
        journal = _read_journal_in_dir(base_fd, session_fd, sid, dir_st)
        checkpoint, checkpoint_identity, checkpoint_changed = _read_optional_private_json(
            session_fd, dir_st, _CHECKPOINT_NAME
        )
        marker, marker_identity, marker_changed = _read_optional_private_json(session_fd, dir_st, _CANCEL_MARKER)
        changed = journal.changed_during_read or checkpoint_changed or marker_changed
        if changed != journal.changed_during_read:
            journal = dataclasses.replace(journal, changed_during_read=True)
        state = _build_review_state(
            sid, journal, checkpoint, marker, heartbeat_interval_s=heartbeat_interval_s, now_ts=now_ts
        )
        return SessionReviewRead(
            journal=journal,
            state=state,
            checkpoint=checkpoint,
            cancel_marker=marker,
            checkpoint_identity=checkpoint_identity,
            cancel_identity=marker_identity,
        )


def list_private_session_ids(base_dir: Path | str) -> list[str]:
    """List valid private session directories with a private regular journal."""
    abs_base = Path(os.path.abspath(os.fspath(base_dir)))
    try:
        base_fd = _open_absolute_dir(abs_base)
    except SessionNotFound:
        return []
    try:
        base_st = os.fstat(base_fd)
        _validate_private_dir(base_st, reason="base")
        found: list[str] = []
        try:
            names = sorted(os.listdir(base_fd))
        except OSError as exc:
            raise UnsafeSessionSource(reason="base_list") from exc
        for name in names:
            if not isinstance(name, str) or not SESSION_ID.fullmatch(name):
                continue
            if is_secret_path(name) or is_vcs_or_config_path(name):
                continue
            session_fd = -1
            try:
                session_fd = os.open(name, _DIR_FLAGS, dir_fd=base_fd)
                dir_st = os.fstat(session_fd)
                _validate_private_dir(dir_st, reason="session")
                journal_st = os.stat(_JOURNAL_NAME, dir_fd=session_fd, follow_symlinks=False)
                _validate_private_file(journal_st, dir_st, reason="journal")
                found.append(name)
            except (OSError, SessionExportGuardError):
                continue
            finally:
                if session_fd >= 0:
                    os.close(session_fd)
        return found
    finally:
        os.close(base_fd)


def select_newest_private_session(base_dir: Path | str) -> str | None:
    ids = list_private_session_ids(base_dir)
    return ids[-1] if ids else None


def _validate_output_path(
    output_path: Path | str, protected_session: tuple[Path | str, str] | None
) -> Path:
    try:
        raw = os.fspath(output_path)
    except TypeError as exc:
        raise UnsafeExportOutput(reason="bad_path") from exc
    if isinstance(raw, bytes):
        raw = os.fsdecode(raw)
    if not isinstance(raw, str) or not raw:
        raise UnsafeExportOutput(reason="empty_path")
    if raw.endswith("/") or raw.endswith(os.sep) or raw.endswith("/.") or raw.endswith("/.."):
        raise UnsafeExportOutput(reason="directory")
    try:
        abs_path = Path(os.path.abspath(raw))
    except (OSError, ValueError, UnicodeError) as exc:
        raise UnsafeExportOutput(reason="bad_path") from exc
    if abs_path.name in ("", ".", ".."):
        raise UnsafeExportOutput(reason="not_regular")
    for candidate in (raw, str(abs_path)):
        if is_secret_path(candidate) or is_vcs_or_config_path(candidate):
            raise UnsafeExportOutput(reason="secret_or_vcs")
    if protected_session is not None:
        base_dir, sid = protected_session
        validate_session_id(sid)
        abs_base = Path(os.path.abspath(os.fspath(base_dir)))
        source_dir = abs_base / sid
        if abs_path == source_dir or abs_path.is_relative_to(source_dir):
            raise UnsafeExportOutput(reason="source_dir")
    return abs_path


def _open_anchor_fd() -> int:
    try:
        return os.open(os.sep, _DIR_FLAGS)
    except OSError as exc:
        raise UnsafeExportOutput(reason="root_open") from exc


def _check_dir_forbidden(st: os.stat_result, forbidden_dirs: set[tuple[int, int]]) -> None:
    if identity_key(st) in forbidden_dirs:
        raise UnsafeExportOutput(reason="source_dir")


def _walk_output_parent(
    abs_path: Path,
    *,
    create_parents: bool,
    forbidden_dirs: set[tuple[int, int]],
    forbidden_files: set[tuple[int, int]],
) -> tuple[int | None, tuple[Path, ...]]:
    """Walk output parents with O_DIRECTORY|O_NOFOLLOW.

    Returns ``(parent_fd, created_paths)`` or ``(None, ())`` when a missing parent
    is permitted (preflight mode with creation allowed).  The caller owns parent_fd.
    """
    parts = abs_path.parent.parts
    fd = _open_anchor_fd()
    created: list[Path] = []
    current = Path(abs_path.anchor or os.sep)
    try:
        st = os.fstat(fd)
        _check_dir_forbidden(st, forbidden_dirs)
        for part in parts[1:]:
            current = current / part
            nxt = -1
            try:
                try:
                    nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
                except FileNotFoundError:
                    if not create_parents:
                        raise UnsafeExportOutput(reason="parent_missing")
                    try:
                        os.mkdir(part, 0o700, dir_fd=fd)
                        created.append(current)
                    except FileExistsError:
                        pass
                    except OSError as exc:
                        raise UnsafeExportOutput(reason="parent_create") from exc
                    try:
                        nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
                    except OSError as exc:
                        raise UnsafeExportOutput(reason="parent_not_followed") from exc
                except OSError as exc:
                    raise UnsafeExportOutput(reason="parent_not_followed") from exc
                child_st = os.fstat(nxt)
                _check_dir_forbidden(child_st, forbidden_dirs)
                if identity_key(child_st) in forbidden_files:
                    raise UnsafeExportOutput(reason="source_overlap")
                os.close(fd)
                fd = nxt
                nxt = -1
            finally:
                if nxt >= 0:
                    os.close(nxt)
        return fd, tuple(created)
    except SessionExportGuardError:
        os.close(fd)
        raise


def _walk_existing_parent_for_check(
    abs_path: Path, *, create_parents: bool, forbidden_dirs: set[tuple[int, int]], forbidden_files: set[tuple[int, int]]
) -> int | None:
    parts = abs_path.parent.parts
    fd = _open_anchor_fd()
    try:
        st = os.fstat(fd)
        _check_dir_forbidden(st, forbidden_dirs)
        for part in parts[1:]:
            try:
                nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if create_parents:
                    os.close(fd)
                    return None
                raise UnsafeExportOutput(reason="parent_missing")
            except OSError as exc:
                raise UnsafeExportOutput(reason="parent_not_followed") from exc
            child_st = os.fstat(nxt)
            try:
                _check_dir_forbidden(child_st, forbidden_dirs)
                if identity_key(child_st) in forbidden_files:
                    raise UnsafeExportOutput(reason="source_overlap")
            except SessionExportGuardError:
                os.close(nxt)
                raise
            os.close(fd)
            fd = nxt
        return fd
    except SessionExportGuardError:
        os.close(fd)
        raise


@dataclass(frozen=True)
class _TargetInfo:
    identity: SourceIdentity
    key: tuple[int, int, int, int, int, int, int, int]


def _inspect_target(
    parent_fd: int, name: str, forbidden_files: set[tuple[int, int]]
) -> _TargetInfo | None:
    parent_st = os.fstat(parent_fd)
    try:
        before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise UnsafeExportOutput(reason="target_stat") from exc
    if stat.S_ISLNK(before.st_mode):
        raise UnsafeExportOutput(reason="symlink")
    if stat.S_ISDIR(before.st_mode):
        raise UnsafeExportOutput(reason="directory")
    if not stat.S_ISREG(before.st_mode):
        raise UnsafeExportOutput(reason="not_regular")
    if before.st_dev != parent_st.st_dev:
        raise UnsafeExportOutput(reason="device")
    if before.st_uid != os.geteuid():
        raise UnsafeExportOutput(reason="uid")
    if before.st_nlink != 1:
        raise UnsafeExportOutput(reason="hardlink")
    if identity_key(before) in forbidden_files:
        raise UnsafeExportOutput(reason="source_overlap")
    file_fd = -1
    try:
        try:
            file_fd = os.open(name, _READ_FILE_FLAGS, dir_fd=parent_fd)
        except OSError as exc:
            raise UnsafeExportOutput(reason="target_open") from exc
        opened = os.fstat(file_fd)
        if stat.S_ISLNK(opened.st_mode) or not stat.S_ISREG(opened.st_mode):
            raise UnsafeExportOutput(reason="not_regular")
        if _stat_key(before) != _stat_key(opened):
            raise UnsafeExportOutput(reason="changed")
        if identity_key(opened) in forbidden_files:
            raise UnsafeExportOutput(reason="source_overlap")
        return _TargetInfo(SourceIdentity.from_stat(opened), _stat_key(opened))
    finally:
        if file_fd >= 0:
            os.close(file_fd)


def _forbidden_sets(
    protected_session: tuple[Path | str, str] | None,
    protected_dir_identity: tuple[int, int] | None,
    protected_file_identities: Sequence[tuple[int, int]],
) -> tuple[set[tuple[int, int]], set[tuple[int, int]]]:
    dirs: set[tuple[int, int]] = set()
    files: set[tuple[int, int]] = set()
    if protected_dir_identity is not None:
        dirs.add((int(protected_dir_identity[0]), int(protected_dir_identity[1])))
    for item in protected_file_identities:
        files.add((int(item[0]), int(item[1])))
    if protected_session is not None and protected_dir_identity is None:
        base_dir, sid = protected_session
        try:
            with _open_private_session_dir(base_dir, sid) as (_bfd, _sfd, _bst, dir_st):
                dirs.add(identity_key(dir_st))
        except SessionExportGuardError:
            # Path containment and existence are checked separately; do not turn
            # preflight into a source read.
            pass
    return dirs, files


def check_export_output(
    output_path: Path | str,
    *,
    protected_session: tuple[Path | str, str] | None = None,
    protected_dir_identity: tuple[int, int] | None = None,
    protected_file_identities: Sequence[tuple[int, int]] = (),
    create_parents: bool = True,
) -> None:
    """Validate output path/policy/containment/existing target without mutating anything."""
    abs_path = _validate_output_path(output_path, protected_session)
    forbidden_dirs, forbidden_files = _forbidden_sets(
        protected_session, protected_dir_identity, protected_file_identities
    )
    parent_fd = _walk_existing_parent_for_check(
        abs_path, create_parents=create_parents, forbidden_dirs=forbidden_dirs, forbidden_files=forbidden_files
    )
    if parent_fd is None:
        return
    try:
        _inspect_target(parent_fd, abs_path.name, forbidden_files)
    finally:
        os.close(parent_fd)


def _temp_name(name: str) -> str:
    prefix = name[:180] if len(name) > 180 else name
    return f".{prefix}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(data):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError("short write")
        written += n


def _verify_protected_source_unchanged(
    protected_session: tuple[Path | str, str] | None,
    protected_dir_identity: tuple[int, int] | None,
    protected_file_identities: Sequence[tuple[int, int]],
) -> None:
    """Re-check the read source descriptor identity before publishing output."""
    if protected_session is None or protected_dir_identity is None or not protected_file_identities:
        return
    base_dir, sid = protected_session
    try:
        with _open_private_session_dir(base_dir, sid) as (_base_fd, session_fd, _base_st, dir_st):
            if identity_key(dir_st) != (
                int(protected_dir_identity[0]),
                int(protected_dir_identity[1]),
            ):
                raise SourceChangedDuringRead()
            expected_journal = protected_file_identities[0]
            try:
                journal_st = os.stat(_JOURNAL_NAME, dir_fd=session_fd, follow_symlinks=False)
            except OSError as exc:
                raise SourceChangedDuringRead() from exc
            if not stat.S_ISREG(journal_st.st_mode) or identity_key(journal_st) != (
                int(expected_journal[0]),
                int(expected_journal[1]),
            ):
                raise SourceChangedDuringRead()
            if len(protected_file_identities) > 1:
                expected_checkpoint = protected_file_identities[1]
                try:
                    checkpoint_st = os.stat(_CHECKPOINT_NAME, dir_fd=session_fd, follow_symlinks=False)
                except OSError as exc:
                    raise SourceChangedDuringRead() from exc
                if not stat.S_ISREG(checkpoint_st.st_mode) or identity_key(checkpoint_st) != (
                    int(expected_checkpoint[0]),
                    int(expected_checkpoint[1]),
                ):
                    raise SourceChangedDuringRead()
    except SessionExportGuardError:
        raise
    except OSError as exc:
        raise SourceChangedDuringRead() from exc


def _verify_parent_chain(
    abs_path: Path, parent_fd: int, forbidden_dirs: set[tuple[int, int]]
) -> None:
    check_fd = _open_anchor_fd()
    try:
        st = os.fstat(check_fd)
        _check_dir_forbidden(st, forbidden_dirs)
        for part in abs_path.parent.parts[1:]:
            try:
                nxt = os.open(part, _DIR_FLAGS, dir_fd=check_fd)
            except OSError as exc:
                raise UnsafeExportOutput(reason="parent_changed") from exc
            child_st = os.fstat(nxt)
            try:
                _check_dir_forbidden(child_st, forbidden_dirs)
            except SessionExportGuardError:
                os.close(nxt)
                raise
            os.close(check_fd)
            check_fd = nxt
        if identity_key(os.fstat(check_fd)) != identity_key(os.fstat(parent_fd)):
            raise UnsafeExportOutput(reason="parent_changed")
    finally:
        os.close(check_fd)


def safe_write_export_text(
    output_path: Path | str,
    text: str,
    *,
    protected_session: tuple[Path | str, str] | None = None,
    protected_dir_identity: tuple[int, int] | None = None,
    protected_file_identities: Sequence[tuple[int, int]] = (),
    create_parents: bool = True,
) -> Path:
    """Atomically write explicit export text to a safe owner-private ``0600`` target."""
    if not isinstance(text, str):
        raise UnsafeExportOutput(reason="bad_payload")
    data = text.encode("utf-8")
    abs_path = _validate_output_path(output_path, protected_session)
    forbidden_dirs, forbidden_files = _forbidden_sets(
        protected_session, protected_dir_identity, protected_file_identities
    )
    parent_fd: int | None = None
    tmp_fd = -1
    tmp_name: str | None = None
    try:
        try:
            parent_fd, _created = _walk_output_parent(
                abs_path, create_parents=create_parents, forbidden_dirs=forbidden_dirs, forbidden_files=forbidden_files
            )
        except SessionExportGuardError:
            raise
        except OSError as exc:
            raise UnsafeExportOutput(reason="parent_open") from exc
        if parent_fd is None:
            raise UnsafeExportOutput(reason="parent_missing")
        target = _inspect_target(parent_fd, abs_path.name, forbidden_files)
        tmp_name = _temp_name(abs_path.name)
        try:
            tmp_fd = os.open(tmp_name, _WRITE_TMP_FLAGS, 0o600, dir_fd=parent_fd)
        except OSError as exc:
            raise UnsafeExportOutput(reason="temp_open") from exc
        try:
            _write_all(tmp_fd, data)
            os.fchmod(tmp_fd, _OUTPUT_MODE)
            os.fsync(tmp_fd)
        except OSError as exc:
            raise UnsafeExportOutput(reason="temp_write") from exc
        finally:
            if tmp_fd >= 0:
                os.close(tmp_fd)
                tmp_fd = -1
        _verify_parent_chain(abs_path, parent_fd, forbidden_dirs)
        _verify_protected_source_unchanged(
            protected_session, protected_dir_identity, protected_file_identities
        )
        latest = _inspect_target(parent_fd, abs_path.name, forbidden_files)
        if (target is None) != (latest is None):
            raise UnsafeExportOutput(reason="changed")
        if target is not None and latest is not None and target.key != latest.key:
            raise UnsafeExportOutput(reason="changed")
        if target is None:
            try:
                os.link(tmp_name, abs_path.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
            except FileExistsError as exc:
                raise UnsafeExportOutput(reason="changed") from exc
            except OSError as exc:
                raise UnsafeExportOutput(reason="publish") from exc
            try:
                os.unlink(tmp_name, dir_fd=parent_fd)
                tmp_name = None
            except OSError as exc:
                raise UnsafeExportOutput(reason="temp_cleanup") from exc
        else:
            try:
                os.replace(tmp_name, abs_path.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                tmp_name = None
            except OSError as exc:
                raise UnsafeExportOutput(reason="publish") from exc
        try:
            os.fsync(parent_fd)
        except OSError as exc:
            raise UnsafeExportOutput(reason="sync") from exc
        try:
            final_st = os.stat(abs_path.name, dir_fd=parent_fd, follow_symlinks=False)
            if not stat.S_ISREG(final_st.st_mode) or (stat.S_IMODE(final_st.st_mode) & 0o777) != _OUTPUT_MODE:
                raise UnsafeExportOutput(reason="mode")
            if final_st.st_uid != os.geteuid():
                raise UnsafeExportOutput(reason="uid")
            if final_st.st_nlink != 1:
                raise UnsafeExportOutput(reason="hardlink")
        except OSError as exc:
            raise UnsafeExportOutput(reason="verify") from exc
        return abs_path
    except SessionExportGuardError:
        raise
    except OSError as exc:
        raise UnsafeExportOutput(reason="io") from exc
    finally:
        if tmp_fd >= 0:
            os.close(tmp_fd)
        if tmp_name is not None and parent_fd is not None:
            try:
                os.unlink(tmp_name, dir_fd=parent_fd)
            except OSError:
                pass
        if parent_fd is not None:
            os.close(parent_fd)
