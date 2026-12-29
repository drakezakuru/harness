"""Explicit, read-only, bounded human session summary (``sqwidix-session-summary.v1``).

Only allowlisted fields from the private owner/session ``session.jsonl`` and optional
``checkpoint.json`` are projected.  The module never writes files itself (the CLI uses
the shared explicit-export output guard), never calls an external service/model/network,
and never wires any handoff bundle.  Source reading reuses the merged
:mod:`harness.session_export_guard` primitives read-only.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .exit_codes import EXIT_CONFLICT, EXIT_OK, EXIT_PARTIAL
from .safety import redact
from .session import READABLE_VERSIONS, VALID_TOOL_INTENT_STATUSES
from .session_export_guard import (
    JournalReadResult,
    SessionExportGuardError,
    SourceIdentity,
    UnsafeSessionSource,
    _CHECKPOINT_NAME,
    _READ_FILE_FLAGS,
    _open_private_session_dir,
    _read_journal_in_dir,
    _stat_key,
    _validate_private_file,
    identity_key,
    validate_session_id,
)

SCHEMA = "sqwidix-session-summary.v1"
VERSION = 1
KIND = "session.summary"

MAX_FIELD_BYTES = 1024
MAX_ITEM_BYTES = 300
MAX_LIST_ITEMS = 8
MAX_OUTPUT_BYTES = 16384
MAX_CHECKPOINT_BYTES = 16_777_216
MAX_JOURNAL_LINE_BYTES = 1_048_576

REDACTION_REPLACEMENT = "[секрет вырезан]"
AUTHORITY_NOTE = (
    "Human-readable snapshot of recorded session data. Read-only; not model context, "
    "not authorization, not live status, not completion/acceptance proof."
)
MODEL_NOTE = "historical recorded observation only; not current model proof or provider health"
IN_FLIGHT_NOTE = "last recorded entries only; not live"
BUILD_UNKNOWN_REASON = "not recorded in allowlisted sources"
ACCEPTANCE_UNKNOWN_REASON = (
    "no trusted explicit acceptance record; finish/partial/aborted/report.acceptance/"
    "goal_verified/summary-card are not human acceptance"
)

__all__ = [
    "CheckpointSnapshot",
    "SummaryOutput",
    "SummarySnapshot",
    "SessionSummaryError",
    "SummaryOutputTooLarge",
    "SCHEMA",
    "VERSION",
    "KIND",
    "MAX_FIELD_BYTES",
    "MAX_ITEM_BYTES",
    "MAX_LIST_ITEMS",
    "MAX_OUTPUT_BYTES",
    "MAX_CHECKPOINT_BYTES",
    "MAX_JOURNAL_LINE_BYTES",
    "JournalLineTooLarge",
    "read_session_snapshot",
    "build_summary",
    "build_summary_output",
    "render_summary_json",
    "render_summary_markdown",
    "summarize_session",
]


class SessionSummaryError(SessionExportGuardError):
    code = "session_summary_failed"
    default_message = "session summary refused"


class SummaryOutputTooLarge(SessionSummaryError):
    code = "summary_output_too_large"
    default_message = "session summary exceeds output bound"


class JournalLineTooLarge(SessionSummaryError):
    code = "journal_line_too_large"
    default_message = "session journal line exceeds internal limit"


@dataclass(frozen=True)
class CheckpointSnapshot:
    """Bounded, privately opened checkpoint result (only allowlisted data retained)."""

    status: str  # present | absent | invalid
    valid: bool
    error: str | None
    version: int | None
    sha256: str | None
    bytes: int | None
    data: dict[str, Any] | None
    identity: SourceIdentity | None
    changed_during_read: bool = False


@dataclass(frozen=True)
class SummarySnapshot:
    """Read-only source snapshot consumed by the bounded projection."""

    session_id: str
    journal: JournalReadResult
    checkpoint: CheckpointSnapshot
    changed_during_read: bool
    read_at: str
    session_dir_identity: tuple[int, int]

    @property
    def staleness(self) -> str:
        return "changed_during_read" if self.changed_during_read else "snapshot"

    @property
    def degraded(self) -> bool:
        return (
            self.journal.skipped_lines > 0
            or self.journal.utf8_replaced_lines > 0
            or self.checkpoint.status == "invalid"
        )

    @property
    def exit_code(self) -> int:
        if self.changed_during_read:
            return EXIT_CONFLICT
        if self.degraded:
            return EXIT_PARTIAL
        return EXIT_OK


@dataclass(frozen=True)
class SummaryOutput:
    summary: dict[str, Any]
    text: str
    json_text: str
    markdown_text: str
    exit_code: int


def _reject_json_constant(value: str) -> Any:
    raise ValueError("unsupported JSON constant")


def _checkpoint_lstat(session_fd: int, dir_st: os.stat_result) -> os.stat_result | None:
    try:
        st = os.stat(_CHECKPOINT_NAME, dir_fd=session_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise UnsafeSessionSource(reason="checkpoint_stat") from exc
    _validate_private_file(st, dir_st, reason="checkpoint")
    return st


def _safe_checkpoint_data(parsed: dict[str, Any]) -> dict[str, Any]:
    """Copy only allowlisted checkpoint keys; nested question options/etc are discarded."""
    allowed = (
        "goal",
        "finished",
        "stop_reason",
        "aborted",
        "abort_effect",
        "phase",
        "step",
        "write_seq",
        "pending_questions",
        "model_route",
    )
    data: dict[str, Any] = {}
    for key in allowed:
        if key not in parsed:
            continue
        if key == "pending_questions":
            raw = parsed[key]
            if isinstance(raw, list):
                items: list[str | None] = []
                for item in raw:
                    if isinstance(item, str):
                        items.append(item)
                    elif isinstance(item, dict) and isinstance(item.get("text"), str):
                        items.append(item["text"])
                    else:
                        items.append(None)
                data[key] = items
            else:
                data[key] = raw
        else:
            data[key] = parsed[key]
    return data


def _preflight_journal_line_cap(session_fd: int, dir_st: os.stat_result, max_line_bytes: int) -> bool:
    """Drain the journal without parsing, fail closed on an over-cap LF line, and
    report whether the source changed during this drain pass."""
    try:
        before = os.stat("session.jsonl", dir_fd=session_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise UnsafeSessionSource(reason="journal_stat") from exc
    _validate_private_file(before, dir_st, reason="journal")
    file_fd = -1
    try:
        try:
            file_fd = os.open("session.jsonl", _READ_FILE_FLAGS, dir_fd=session_fd)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise UnsafeSessionSource(reason="journal_open") from exc
        opened = os.fstat(file_fd)
        _validate_private_file(opened, dir_st, reason="journal")
        if _stat_key(before) != _stat_key(opened):
            raise UnsafeSessionSource(reason="journal_changed_open")
        current = 0
        while True:
            chunk = os.read(file_fd, 65536)
            if not chunk:
                break
            start = 0
            while True:
                idx = chunk.find(b"\n", start)
                if idx < 0:
                    current += len(chunk) - start
                    if current > max_line_bytes:
                        raise JournalLineTooLarge()
                    break
                current += idx - start
                if current > max_line_bytes:
                    raise JournalLineTooLarge()
                current = 0
                start = idx + 1
        try:
            after = os.fstat(file_fd)
        except OSError:
            return True
        try:
            path_after = os.stat("session.jsonl", dir_fd=session_fd, follow_symlinks=False)
        except OSError:
            return True
        return _stat_key(opened) != _stat_key(after) or _stat_key(opened) != _stat_key(path_after)
    finally:
        if file_fd >= 0:
            os.close(file_fd)


def _read_checkpoint_snapshot(
    session_fd: int,
    dir_st: os.stat_result,
    baseline: os.stat_result | None,
    max_bytes: int,
) -> CheckpointSnapshot:
    before = _checkpoint_lstat(session_fd, dir_st)
    if before is None:
        changed = baseline is not None
        return CheckpointSnapshot("absent", False, None, None, None, None, None, None, changed)

    changed = baseline is None or _stat_key(baseline) != _stat_key(before)
    if before.st_size > max_bytes:
        try:
            after = os.stat(_CHECKPOINT_NAME, dir_fd=session_fd, follow_symlinks=False)
            changed = changed or _stat_key(before) != _stat_key(after)
        except OSError:
            changed = True
        return CheckpointSnapshot(
            "invalid",
            False,
            "too_large",
            None,
            None,
            None,
            None,
            SourceIdentity.from_stat(before),
            changed,
        )

    file_fd = -1
    try:
        try:
            file_fd = os.open(_CHECKPOINT_NAME, _READ_FILE_FLAGS, dir_fd=session_fd)
        except FileNotFoundError:
            return CheckpointSnapshot("absent", False, None, None, None, None, None, None, True)
        except OSError as exc:
            raise UnsafeSessionSource(reason="checkpoint_open") from exc
        opened = os.fstat(file_fd)
        _validate_private_file(opened, dir_st, reason="checkpoint")
        if _stat_key(before) != _stat_key(opened):
            raise UnsafeSessionSource(reason="checkpoint_changed_open")
        if opened.st_size > max_bytes:
            try:
                after = os.stat(_CHECKPOINT_NAME, dir_fd=session_fd, follow_symlinks=False)
                path_changed = _stat_key(opened) != _stat_key(after)
            except OSError:
                path_changed = True
            try:
                fd_after = os.fstat(file_fd)
                fd_changed = _stat_key(opened) != _stat_key(fd_after)
            except OSError:
                fd_changed = True
            return CheckpointSnapshot(
                "invalid",
                False,
                "too_large",
                None,
                None,
                None,
                None,
                SourceIdentity.from_stat(opened),
                changed or path_changed or fd_changed,
            )

        hasher = hashlib.sha256()
        chunks = bytearray()
        truncated_read = False
        while len(chunks) <= max_bytes:
            chunk = os.read(file_fd, 65536)
            if not chunk:
                break
            hasher.update(chunk)
            chunks.extend(chunk)
            if len(chunks) > max_bytes:
                truncated_read = True
                break
        raw = bytes(chunks)
        bytes_read = len(raw)
        try:
            after = os.fstat(file_fd)
            fd_changed = _stat_key(opened) != _stat_key(after)
        except OSError:
            fd_changed = True
        try:
            path_after = os.stat(_CHECKPOINT_NAME, dir_fd=session_fd, follow_symlinks=False)
            path_changed = _stat_key(opened) != _stat_key(path_after)
        except OSError:
            path_changed = True
        changed = changed or fd_changed or path_changed or opened.st_size != bytes_read or truncated_read
        identity = SourceIdentity.from_stat(opened)

        if truncated_read:
            return CheckpointSnapshot(
                "invalid", False, "too_large", None, hasher.hexdigest(), bytes_read, None, identity, changed
            )

        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return CheckpointSnapshot(
                "invalid", False, "invalid_utf8", None, hasher.hexdigest(), bytes_read, None, identity, changed
            )
        try:
            parsed = json.loads(text, parse_constant=_reject_json_constant)
        except (ValueError, TypeError, OverflowError):
            return CheckpointSnapshot(
                "invalid", False, "invalid_json", None, hasher.hexdigest(), bytes_read, None, identity, changed
            )
        if not isinstance(parsed, dict):
            return CheckpointSnapshot(
                "invalid", False, "invalid_json", None, hasher.hexdigest(), bytes_read, None, identity, changed
            )
        version = parsed.get("version")
        if type(version) is not int or version not in READABLE_VERSIONS:
            return CheckpointSnapshot(
                "invalid",
                False,
                "unsupported_version",
                version if type(version) is int else None,
                hasher.hexdigest(),
                bytes_read,
                None,
                identity,
                changed,
            )
        return CheckpointSnapshot(
            "present",
            True,
            None,
            version,
            hasher.hexdigest(),
            bytes_read,
            _safe_checkpoint_data(parsed),
            identity,
            changed,
        )
    finally:
        if file_fd >= 0:
            os.close(file_fd)


def read_session_snapshot(
    base_dir: Path | str,
    session_id: str,
    *,
    read_at: str | None = None,
    max_checkpoint_bytes: int = MAX_CHECKPOINT_BYTES,
) -> SummarySnapshot:
    """Safely read the private journal + optional checkpoint into an in-memory snapshot."""
    sid = validate_session_id(session_id)
    stamp = read_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with _open_private_session_dir(base_dir, sid) as (base_fd, session_fd, _base_st, dir_st):
        baseline = _checkpoint_lstat(session_fd, dir_st)
        preflight_changed = _preflight_journal_line_cap(session_fd, dir_st, MAX_JOURNAL_LINE_BYTES)
        journal = _read_journal_in_dir(base_fd, session_fd, sid, dir_st)
        checkpoint = _read_checkpoint_snapshot(session_fd, dir_st, baseline, max_checkpoint_bytes)

        dir_changed = False
        try:
            path_dir = os.stat(sid, dir_fd=base_fd, follow_symlinks=False)
            fd_dir = os.fstat(session_fd)
            if _stat_key(dir_st) != _stat_key(path_dir) or _stat_key(dir_st) != _stat_key(fd_dir):
                dir_changed = True
        except OSError:
            dir_changed = True

        journal_recheck_changed = False
        try:
            jst = os.stat("session.jsonl", dir_fd=session_fd, follow_symlinks=False)
            if _stat_key(jst) != _stat_key(journal.post_read_identity):
                journal_recheck_changed = True
        except OSError:
            journal_recheck_changed = True

        checkpoint_recheck_changed = False
        try:
            cst = os.stat(_CHECKPOINT_NAME, dir_fd=session_fd, follow_symlinks=False)
            if checkpoint.identity is None:
                checkpoint_recheck_changed = True
            elif _stat_key(cst) != _stat_key(checkpoint.identity):
                checkpoint_recheck_changed = True
        except FileNotFoundError:
            if checkpoint.status != "absent":
                checkpoint_recheck_changed = True
        except OSError:
            checkpoint_recheck_changed = True

        changed = (
            preflight_changed
            or journal.changed_during_read
            or checkpoint.changed_during_read
            or dir_changed
            or journal_recheck_changed
            or checkpoint_recheck_changed
        )
        return SummarySnapshot(
            session_id=sid,
            journal=journal,
            checkpoint=checkpoint,
            changed_during_read=changed,
            read_at=stamp,
            session_dir_identity=identity_key(dir_st),
        )


# ---------------------------------------------------------------------------
# Bounded projection helpers


def _strip_controls(text: str) -> str:
    out: list[str] = []
    for ch in text:
        cp = ord(ch)
        if cp in (0x0A, 0x0D, 0x0B, 0x0C, 0x85, 0x2028, 0x2029):
            out.append(" ")
            continue
        if cp < 0x20 or 0x7F <= cp <= 0x9F:
            out.append(" ")
            continue
        if unicodedata.category(ch) in ("Cf", "Cs", "Zl", "Zp"):
            continue
        out.append(ch)
    return "".join(out)


def _clean_text(text: str) -> str:
    cleaned = _strip_controls(text)
    cleaned = redact(cleaned)
    return _strip_controls(cleaned)


def _truncate_utf8(text: str, limit: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text, False
    if limit <= 0:
        return "", True
    kept = encoded[:limit].decode("utf-8", errors="ignore")
    return kept, True


_MD_ESCAPE_PUNCT = frozenset(
    ch for ch in '!"#$%&\'()*+,-./:;<=>?@[\\]^`{|}~' if ch not in "_-,"
)


def _md_escape_segment(text: str) -> str:
    out: list[str] = []
    for ch in text:
        if ch == "&":
            out.append("&amp;")
        elif ch == "<":
            out.append("&lt;")
        elif ch == ">":
            out.append("&gt;")
        elif ch == '"':
            out.append("&quot;")
        elif ch == "'":
            out.append("&#39;")
        elif ch in _MD_ESCAPE_PUNCT:
            out.append(f"&#{ord(ch)};")
        else:
            out.append(ch)
    return "".join(out)


def _md_escape(text: str) -> str:
    """Render untrusted source text as inert plain Markdown/HTML.

    All link/image/URI/HTML/code/table punctuation is encoded as HTML entities
    while the redaction replacement marker remains visibly recognizable.  Letters,
    digits, spaces, underscores and hyphens stay readable for synthetic markers.
    """
    cleaned = _clean_text(text)
    parts = cleaned.split(REDACTION_REPLACEMENT)
    return REDACTION_REPLACEMENT.join(_md_escape_segment(part) for part in parts)


def _md_meta(text: str) -> str:
    """Minimal HTML escaping for host-controlled metadata fields (no user links)."""
    cleaned = _clean_text(text)
    return (
        cleaned.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("`", "&#96;")
    )


def _provenance(
    source: str, seq: int | None, field: str, kind: str | None, actor: str
) -> dict[str, Any]:
    return {"source": source, "seq": seq, "field": field, "kind": kind, "actor": actor}


def _pointer(source: str, seq: int | None, field: str) -> dict[str, Any]:
    return {"source": source, "seq": seq, "field": field}


def _value(
    status: str,
    value: Any = None,
    provenance: dict[str, Any] | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    return {"status": status, "value": value, "provenance": provenance, "reason": reason}


def _is_bool(value: Any) -> bool:
    return type(value) is bool


def _is_int(value: Any) -> bool:
    return type(value) is int


def _is_str(value: Any) -> bool:
    return type(value) is str


def _is_number(value: Any) -> bool:
    return (type(value) is int) or (type(value) is float and math.isfinite(value))


class _Projector:
    def __init__(
        self,
        snapshot: SummarySnapshot,
        *,
        field_cap: int = MAX_FIELD_BYTES,
        item_cap: int = MAX_ITEM_BYTES,
        list_cap: int = MAX_LIST_ITEMS,
    ) -> None:
        self.snap = snapshot
        self.journal = snapshot.journal
        self.cp = snapshot.checkpoint
        self.field_cap = field_cap
        self.item_cap = item_cap
        self.list_cap = list_cap
        self.truncations: list[dict[str, Any]] = []
        self.omissions: list[dict[str, Any]] = []
        self.records: list[tuple[int, dict[str, Any]]] = [
            (seq, rec) for seq, rec in zip(self.journal.record_seqs, self.journal.records)
        ]

    # -- bounded strings ----------------------------------------------------

    def _bounded_str(
        self,
        value: str,
        *,
        path: str,
        pointer: dict[str, Any],
        item: bool = False,
        cap: int | None = None,
    ) -> str:
        clean = _clean_text(value)
        limit = self.field_cap if cap is None else cap
        if item and cap is None:
            limit = self.item_cap
        original = len(clean.encode("utf-8"))
        kept, cut = _truncate_utf8(clean, limit)
        if cut:
            self.truncations.append(
                {
                    "path": path,
                    "original_bytes": original,
                    "kept_bytes": len(kept.encode("utf-8")),
                    "pointer": pointer,
                }
            )
        return kept

    def _omission(self, path: str, omitted_count: int, pointer: dict[str, Any]) -> None:
        if omitted_count <= 0:
            return
        self.omissions.append({"path": path, "omitted_count": omitted_count, "pointer": pointer})

    # -- generic typed extraction ------------------------------------------

    def _typed_value(
        self,
        source_data: dict[str, Any] | None,
        field: str,
        expected: str,
        *,
        source: str,
        seq: int | None,
        kind: str | None,
        actor: str,
        path: str,
        pointer_field: str | None = None,
        item: bool = False,
        missing_status: str = "absent",
        missing_reason: str = "not present in source",
        invalid_reason: str = "invalid recorded value type",
        null_status: str = "not_recorded",
    ) -> dict[str, Any]:
        pfield = pointer_field or field
        pointer = _pointer(source, seq, pfield)
        prov = _provenance(source, seq, pfield, kind, actor)
        if source_data is None or field not in source_data:
            if missing_status == "absent":
                return _value("absent", None, None, missing_reason)
            return _value(missing_status, None, None, missing_reason)
        raw = source_data[field]
        if raw is None:
            return _value(null_status, None, prov, "recorded as null")
        ok = False
        if expected == "bool":
            ok = _is_bool(raw)
        elif expected == "int":
            ok = _is_int(raw)
        elif expected == "str":
            ok = _is_str(raw)
        elif expected == "number":
            ok = _is_number(raw)
        if not ok:
            return _value("invalid", None, prov, invalid_reason)
        if expected == "str":
            return _value("present", self._bounded_str(raw, path=path, pointer=pointer, item=item), prov, None)
        return _value("present", raw, prov, None)

    # -- sections -----------------------------------------------------------

    def _source(self) -> dict[str, Any]:
        last_valid = self.journal.record_seqs[-1] if self.journal.record_seqs else 0
        cp = self.cp
        return {
            "session_id": self.snap.session_id,
            "read_at": self.snap.read_at,
            "staleness": self.snap.staleness,
            "source_changed_during_read": bool(self.snap.changed_during_read),
            "journal": {
                "path": "session.jsonl",
                "sha256": self.journal.sha256,
                "bytes": self.journal.bytes_read,
                "physical_lines": self.journal.physical_lines,
                "valid_records": self.journal.valid_records,
                "skipped_lines": self.journal.skipped_lines,
                "blank_lines": self.journal.blank_lines,
                "utf8_replaced_lines": self.journal.utf8_replaced_lines,
                "last_valid_seq": last_valid,
            },
            "checkpoint": {
                "path": "checkpoint.json",
                "status": cp.status,
                "version": cp.version,
                "sha256": cp.sha256,
                "bytes": cp.bytes,
                "error": cp.error,
            },
        }

    def _goal(self) -> dict[str, Any]:
        cp_goal_raw: str | None = None
        cp_goal_invalid = False
        if self.cp.valid and self.cp.data is not None and "goal" in self.cp.data:
            raw = self.cp.data["goal"]
            if _is_str(raw) and raw.strip():
                cp_goal_raw = raw
            else:
                cp_goal_invalid = True

        journal_latest: tuple[int, dict[str, Any]] | None = None
        for seq, rec in self.records:
            kind = rec.get("kind")
            if kind in ("start", "resume") and "task" in rec:
                journal_latest = (seq, rec)

        journal_candidate: tuple[int, str, str, str | None] | None = None
        journal_invalid = False
        if journal_latest is not None:
            seq, rec = journal_latest
            kind = rec.get("kind")
            raw = rec.get("task")
            if _is_str(raw) and raw.strip():
                journal_candidate = (seq, raw, "task", kind if _is_str(kind) else None)
            else:
                journal_invalid = True

        cp_prov = _provenance("checkpoint.json", None, "goal", None, "recorded")
        cp_ptr = _pointer("checkpoint.json", None, "goal")

        if cp_goal_raw is not None:
            value = self._bounded_str(cp_goal_raw, path="goal", pointer=cp_ptr)
            alternate = None
            if journal_candidate is not None and journal_candidate[1] != cp_goal_raw:
                jseq, jraw, jfield, jkind = journal_candidate
                jprov = _provenance("session.jsonl", jseq, jfield, jkind, "recorded")
                jptr = _pointer("session.jsonl", jseq, jfield)
                jvalue = self._bounded_str(jraw, path="goal.alternate", pointer=jptr)
                alternate = {
                    "status": "present",
                    "value": jvalue,
                    "provenance": jprov,
                    "trust": "untrusted_recorded_text",
                    "reason": None,
                }
            return {
                "status": "present",
                "value": value,
                "provenance": cp_prov,
                "trust": "untrusted_recorded_text",
                "reason": None,
                "alternate": alternate,
            }

        if journal_candidate is not None:
            jseq, jraw, jfield, jkind = journal_candidate
            jprov = _provenance("session.jsonl", jseq, jfield, jkind, "recorded")
            jptr = _pointer("session.jsonl", jseq, jfield)
            value = self._bounded_str(jraw, path="goal", pointer=jptr)
            return {
                "status": "present",
                "value": value,
                "provenance": jprov,
                "trust": "untrusted_recorded_text",
                "reason": None,
                "alternate": None,
            }

        if cp_goal_invalid or journal_invalid:
            return {
                "status": "invalid",
                "value": None,
                "provenance": None,
                "trust": "untrusted_recorded_text",
                "reason": "recorded goal is invalid",
                "alternate": None,
            }
        return {
            "status": "unknown",
            "value": None,
            "provenance": None,
            "trust": "untrusted_recorded_text",
            "reason": "no recorded goal",
            "alternate": None,
        }

    def _checkpoint_value(self, field: str, expected: str, *, path: str) -> dict[str, Any]:
        if self.cp.status == "absent":
            return _value("absent", None, None, "checkpoint absent")
        if self.cp.status == "invalid":
            return _value("invalid", None, None, "checkpoint invalid")
        return self._typed_value(
            self.cp.data,
            field,
            expected,
            source="checkpoint.json",
            seq=None,
            kind=None,
            actor="recorded",
            path=path,
            missing_reason="not present in checkpoint",
        )

    def _pending_questions(self) -> dict[str, Any]:
        if self.cp.status == "absent":
            return _value("absent", None, None, "checkpoint absent")
        if self.cp.status == "invalid":
            return _value("invalid", None, None, "checkpoint invalid")
        data = self.cp.data or {}
        prov = _provenance("checkpoint.json", None, "pending_questions", None, "recorded")
        ptr = _pointer("checkpoint.json", None, "pending_questions")
        if "pending_questions" not in data:
            return _value("absent", None, None, "not present in checkpoint")
        raw = data["pending_questions"]
        if raw is None:
            return _value("not_recorded", None, prov, "recorded as null")
        if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
            return _value("invalid", None, prov, "invalid recorded value type")
        total = len(raw)
        kept_items = raw[: max(0, self.list_cap)]
        values: list[str] = []
        for index, item in enumerate(kept_items):
            values.append(
                self._bounded_str(
                    item,
                    path=f"state.checkpoint.pending_questions[{index}]",
                    pointer=ptr,
                    item=True,
                )
            )
        omitted = total - len(values)
        if omitted > 0:
            self._omission("state.checkpoint.pending_questions", omitted, ptr)
        return _value("present", values, prov, None)

    def _select_report(self) -> tuple[int, dict[str, Any]] | None:
        any_report: tuple[int, dict[str, Any]] | None = None
        root_report: tuple[int, dict[str, Any]] | None = None
        for seq, rec in self.records:
            if rec.get("kind") != "report":
                continue
            any_report = (seq, rec)
            if rec.get("agent") == "root":
                root_report = (seq, rec)
        return root_report if root_report is not None else any_report

    def _last_report(self, report: tuple[int, dict[str, Any]] | None) -> dict[str, Any]:
        if report is None:
            return {
                "status": "not_recorded",
                "seq": None,
                "finish_type": "unknown",
                "stop_reason": _value("absent", None, None, "no report record"),
                "partial": _value("absent", None, None, "no report record"),
                "aborted": _value("absent", None, None, "no report record"),
                "summary": _value("absent", None, None, "no report record"),
            }
        seq, rec = report
        kind = rec.get("kind") if _is_str(rec.get("kind")) else "report"
        stop_reason = self._typed_value(
            rec,
            "stop_reason",
            "str",
            source="session.jsonl",
            seq=seq,
            kind=kind,
            actor="recorded",
            path="state.last_report.stop_reason",
            missing_reason="not present in report",
        )
        partial = self._typed_value(
            rec,
            "partial",
            "bool",
            source="session.jsonl",
            seq=seq,
            kind=kind,
            actor="recorded",
            path="state.last_report.partial",
            missing_reason="not present in report",
        )
        aborted = self._typed_value(
            rec,
            "aborted",
            "bool",
            source="session.jsonl",
            seq=seq,
            kind=kind,
            actor="recorded",
            path="state.last_report.aborted",
            missing_reason="not present in report",
        )
        summary = self._typed_value(
            rec,
            "summary",
            "str",
            source="session.jsonl",
            seq=seq,
            kind=kind,
            actor="model_reported",
            path="state.last_report.summary",
            pointer_field="report.summary",
            missing_reason="not present in report",
        )
        if any(item.get("status") == "invalid" for item in (stop_reason, partial, aborted, summary)):
            finish_type = "unknown"
        elif aborted.get("status") == "present" and aborted.get("value") is True:
            finish_type = "aborted"
        elif partial.get("status") == "present" and partial.get("value") is True:
            finish_type = "partial"
        else:
            finish_type = "finish"
        return {
            "status": "present",
            "seq": seq,
            "finish_type": finish_type,
            "stop_reason": stop_reason,
            "partial": partial,
            "aborted": aborted,
            "summary": summary,
        }

    @staticmethod
    def _is_step_record(rec: dict[str, Any]) -> bool:
        kind = rec.get("kind")
        if kind is None or kind == "":
            return "action" in rec or "note" in rec
        if kind in ("step", "step_done", "progress_heartbeat"):
            return True
        return False

    def _last_step(self) -> dict[str, Any]:
        found: tuple[int, dict[str, Any]] | None = None
        for seq, rec in self.records:
            if self._is_step_record(rec):
                found = (seq, rec)
        if found is None:
            return _value("absent", None, None, "no recorded step")
        seq, rec = found
        kind = rec.get("kind") if _is_str(rec.get("kind")) else None
        prov = _provenance("session.jsonl", seq, "last_step", kind, "recorded")

        actor_raw = rec.get("agent")
        step_raw = rec.get("step")
        if kind == "progress_heartbeat":
            action_raw = "progress_heartbeat"
            action_field = "kind"
            if "what" in rec and rec.get("what") is not None:
                note_raw = rec.get("what")
                note_field = "what"
            elif "note" in rec and rec.get("note") is not None:
                note_raw = rec.get("note")
                note_field = "note"
            else:
                note_raw = None
                note_field = "note"
        else:
            action_raw = rec.get("action")
            action_field = "action"
            note_raw = rec.get("note")
            note_field = "note"

        if (
            not _is_str(actor_raw)
            or not actor_raw
            or not _is_int(step_raw)
            or not _is_str(action_raw)
            or not action_raw
            or not _is_str(note_raw)
        ):
            return _value("invalid", None, prov, "recorded step fields have invalid types")

        actor_value = self._bounded_str(
            actor_raw, path="state.last_step.actor", pointer=_pointer("session.jsonl", seq, "agent")
        )
        step_value = step_raw
        action_value = self._bounded_str(
            action_raw,
            path="state.last_step.action",
            pointer=_pointer("session.jsonl", seq, action_field),
            item=True,
        )
        note_value = self._bounded_str(
            note_raw,
            path="state.last_step.note",
            pointer=_pointer("session.jsonl", seq, note_field),
        )
        return _value(
            "present",
            {
                "seq": seq,
                "actor": actor_value,
                "step": step_value,
                "action": action_value,
                "note": note_value,
            },
            prov,
            None,
        )

    def _in_flight_entry(self, index: int, seq: int, rec: dict[str, Any]) -> dict[str, Any]:
        kind_raw = rec.get("kind")
        kind = kind_raw if _is_str(kind_raw) else "record"
        base = "state.last_in_flight.entries"
        base_path = f"{base}[{index}]"
        actor = self._typed_value(
            rec,
            "agent",
            "str",
            source="session.jsonl",
            seq=seq,
            kind=kind,
            actor="recorded",
            path=f"{base_path}.actor",
            item=True,
            missing_status="not_recorded",
            missing_reason="actor not recorded",
            null_status="not_recorded",
        )
        if kind == "turn_interrupted":
            status = self._typed_value(
                rec,
                "status",
                "str",
                source="session.jsonl",
                seq=seq,
                kind=kind,
                actor="recorded",
                path=f"{base_path}.status",
                item=True,
                missing_status="not_recorded",
                missing_reason="status not recorded",
                null_status="not_recorded",
            )
        else:
            status = self._typed_value(
                rec,
                "status",
                "str",
                source="session.jsonl",
                seq=seq,
                kind=kind,
                actor="recorded",
                path=f"{base_path}.status",
                item=True,
                missing_status="not_recorded",
                missing_reason="status not recorded",
                null_status="not_recorded",
            )
        tool = self._typed_value(
            rec,
            "tool",
            "str",
            source="session.jsonl",
            seq=seq,
            kind=kind,
            actor="recorded",
            path=f"{base_path}.tool",
            item=True,
            missing_reason="not present in record",
        )
        step = self._typed_value(
            rec,
            "step",
            "int",
            source="session.jsonl",
            seq=seq,
            kind=kind,
            actor="recorded",
            path=f"{base_path}.step",
            missing_reason="not present in record",
        )
        reason = self._typed_value(
            rec,
            "reason",
            "str",
            source="session.jsonl",
            seq=seq,
            kind=kind,
            actor="recorded",
            path=f"{base_path}.reason",
            item=True,
            missing_reason="not present in record",
        )
        workspace_status = self._typed_value(
            rec,
            "workspace_status",
            "str",
            source="session.jsonl",
            seq=seq,
            kind=kind,
            actor="recorded",
            path=f"{base_path}.workspace_status",
            item=True,
            missing_reason="not present in record",
        )
        effects = self._typed_value(
            rec,
            "effects_may_repeat",
            "bool",
            source="session.jsonl",
            seq=seq,
            kind=kind,
            actor="recorded",
            path=f"{base_path}.effects_may_repeat",
            missing_reason="not present in record",
        )
        return {
            "seq": seq,
            "kind": kind,
            "actor": actor,
            "status": status,
            "tool": tool,
            "step": step,
            "reason": reason,
            "workspace_status": workspace_status,
            "effects_may_repeat": effects,
        }

    def _last_in_flight(self) -> dict[str, Any]:
        latest_valid_by_intent: dict[str, tuple[int, dict[str, Any]]] = {}
        for seq, rec in self.records:
            if rec.get("kind") != "tool_intent":
                continue
            intent_id = rec.get("intent_id")
            if not (_is_str(intent_id) and intent_id):
                continue
            status = rec.get("status")
            if not (_is_str(status) and status in VALID_TOOL_INTENT_STATUSES):
                continue
            current = latest_valid_by_intent.get(intent_id)
            if current is None or seq > current[0]:
                latest_valid_by_intent[intent_id] = (seq, rec)
        candidates: list[tuple[int, dict[str, Any]]] = []
        for seq, rec in self.records:
            kind = rec.get("kind")
            if kind == "tool_intent":
                intent_id = rec.get("intent_id")
                if _is_str(intent_id) and intent_id:
                    latest = latest_valid_by_intent.get(intent_id)
                    if latest is None or latest[0] != seq:
                        continue
                status = rec.get("status")
                if _is_str(status) and status in ("pending", "running", "interrupted"):
                    candidates.append((seq, rec))
            elif kind == "turn_interrupted":
                candidates.append((seq, rec))
        candidates.sort(key=lambda item: item[0])
        total = len(candidates)
        kept = candidates[-self.list_cap :] if self.list_cap > 0 else []
        omitted = total - len(kept)
        if omitted > 0:
            first_omitted_seq = candidates[0][0] if total else None
            first_kind = candidates[0][1].get("kind") if total else "entries"
            self._omission(
                "state.last_in_flight.entries",
                omitted,
                _pointer("session.jsonl", first_omitted_seq, first_kind if _is_str(first_kind) else "entries"),
            )
        entries = [self._in_flight_entry(i, seq, rec) for i, (seq, rec) in enumerate(kept)]
        status = "present" if kept else "not_recorded"
        return {
            "status": status,
            "entries": entries,
            "omitted_count": omitted,
            "note": IN_FLIGHT_NOTE,
        }

    def _recorded_state(self, cp_finished: dict[str, Any], report_exists: bool) -> str:
        if self.cp.valid and cp_finished.get("status") == "present" and _is_bool(cp_finished.get("value")):
            return "checkpoint_finished" if cp_finished["value"] is True else "checkpoint_incomplete"
        if not self.cp.valid and report_exists:
            return "last_report_only"
        return "unknown"

    def _state(self) -> dict[str, Any]:
        report = self._select_report()
        last_report = self._last_report(report)
        if self.cp.status == "present":
            finished = self._checkpoint_value("finished", "bool", path="state.checkpoint.finished")
            stop_reason = self._checkpoint_value("stop_reason", "str", path="state.checkpoint.stop_reason")
            aborted = self._checkpoint_value("aborted", "bool", path="state.checkpoint.aborted")
            abort_effect = self._checkpoint_value("abort_effect", "str", path="state.checkpoint.abort_effect")
            phase = self._checkpoint_value("phase", "str", path="state.checkpoint.phase")
            step = self._checkpoint_value("step", "int", path="state.checkpoint.step")
            write_seq = self._checkpoint_value("write_seq", "int", path="state.checkpoint.write_seq")
            pending = self._pending_questions()
        else:
            reason = "checkpoint absent" if self.cp.status == "absent" else "checkpoint invalid"
            wrap_status = "absent" if self.cp.status == "absent" else "invalid"
            finished = _value(wrap_status, None, None, reason)
            stop_reason = _value(wrap_status, None, None, reason)
            aborted = _value(wrap_status, None, None, reason)
            abort_effect = _value(wrap_status, None, None, reason)
            phase = _value(wrap_status, None, None, reason)
            step = _value(wrap_status, None, None, reason)
            write_seq = _value(wrap_status, None, None, reason)
            pending = _value(wrap_status, None, None, reason)
        return {
            "recorded_state": self._recorded_state(finished, report is not None),
            "checkpoint": {
                "status": self.cp.status,
                "finished": finished,
                "stop_reason": stop_reason,
                "aborted": aborted,
                "abort_effect": abort_effect,
                "phase": phase,
                "step": step,
                "write_seq": write_seq,
                "pending_questions": pending,
            },
            "last_report": last_report,
            "last_step": self._last_step(),
            "last_in_flight": self._last_in_flight(),
        }

    def _model(self) -> dict[str, Any]:
        latest_fallback: tuple[int, dict[str, Any]] | None = None
        for seq, rec in self.records:
            if rec.get("kind") == "model_fallback":
                latest_fallback = (seq, rec)
        if latest_fallback is None:
            observed = _value("unknown", None, None, "no explicit model record")
            model_status = "unknown"
        else:
            seq, rec = latest_fallback
            prov = _provenance("session.jsonl", seq, "model_fallback", "model_fallback", "recorded")
            requested = rec.get("requested_model")
            fb = rec.get("model_fallback")
            actual = fb.get("actual_model") if isinstance(fb, dict) else None
            reason_raw = fb.get("reason") if isinstance(fb, dict) else None
            if (
                _is_str(requested)
                and requested.strip()
                and _is_str(actual)
                and actual.strip()
                and isinstance(fb, dict)
                and _is_str(reason_raw)
                and reason_raw.strip()
            ):
                requested_value = self._bounded_str(
                    requested,
                    path="model.observed.requested_model",
                    pointer=_pointer("session.jsonl", seq, "model_fallback.requested_model"),
                )
                actual_value = self._bounded_str(
                    actual,
                    path="model.observed.actual_model",
                    pointer=_pointer("session.jsonl", seq, "model_fallback.actual_model"),
                )
                reason_value = self._bounded_str(
                    reason_raw,
                    path="model.observed.reason",
                    pointer=_pointer("session.jsonl", seq, "model_fallback.reason"),
                )
                observed = _value(
                    "present",
                    {
                        "requested_model": requested_value,
                        "actual_model": actual_value,
                        "reason": reason_value,
                    },
                    prov,
                    None,
                )
                model_status = "present"
            else:
                observed = _value("invalid", None, prov, "model_fallback record is malformed")
                model_status = "invalid"

        if self.cp.status == "absent":
            route = _value("absent", None, None, "checkpoint absent")
        elif self.cp.status == "invalid":
            route = _value("invalid", None, None, "checkpoint invalid")
        else:
            route = self._typed_value(
                self.cp.data,
                "model_route",
                "str",
                source="checkpoint.json",
                seq=None,
                kind=None,
                actor="recorded",
                path="model.route",
                missing_reason="not present in checkpoint",
            )
        return {"status": model_status, "observed": observed, "route": route, "note": MODEL_NOTE}

    def build(self) -> dict[str, Any]:
        source = self._source()
        goal = self._goal()
        state = self._state()
        model = self._model()
        build_value = _value("unknown", None, None, BUILD_UNKNOWN_REASON)
        acceptance = _value("not_recorded", None, None, ACCEPTANCE_UNKNOWN_REASON)
        return {
            "schema": SCHEMA,
            "version": VERSION,
            "kind": KIND,
            "authority": {
                "human_read_only": True,
                "model_context": False,
                "executes": False,
                "grants_permissions": False,
                "note": AUTHORITY_NOTE,
            },
            "source": source,
            "goal": goal,
            "state": state,
            "model": model,
            "build": build_value,
            "acceptance": acceptance,
            "redaction": {
                "applied": True,
                "replacement": REDACTION_REPLACEMENT,
                "rules": "safety.redact",
            },
            "limits": {
                "field_bytes": MAX_FIELD_BYTES,
                "item_bytes": MAX_ITEM_BYTES,
                "list_items": MAX_LIST_ITEMS,
                "output_bytes": MAX_OUTPUT_BYTES,
                "checkpoint_bytes": MAX_CHECKPOINT_BYTES,
            },
            "truncated": bool(self.truncations or self.omissions),
            "truncations": self.truncations,
            "omissions": self.omissions,
        }


def build_summary(
    snapshot: SummarySnapshot,
    *,
    field_cap: int = MAX_FIELD_BYTES,
    item_cap: int = MAX_ITEM_BYTES,
    list_cap: int = MAX_LIST_ITEMS,
) -> dict[str, Any]:
    """Project a snapshot into the fixed ``sqwidix-session-summary.v1`` object."""
    return _Projector(snapshot, field_cap=field_cap, item_cap=item_cap, list_cap=list_cap).build()


# ---------------------------------------------------------------------------
# Renderers


def _md_bool(value: Any) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    return _md_escape(str(value))


def _md_value(value: dict[str, Any], *, item: bool = False) -> str:
    status = value.get("status")
    if status == "present":
        val = value.get("value")
        if _is_bool(val):
            return _md_bool(val)
        if _is_str(val):
            return _md_escape(val)
        if _is_int(val) or (type(val) is float and math.isfinite(val)):
            return str(val)
        if isinstance(val, list):
            return ", ".join(_md_escape(str(v)) for v in val)
        if val is None:
            return "not_recorded"
        return _md_bool(val) if _is_bool(val) else _md_escape(str(val))
    if status == "unknown":
        return "unknown"
    if status == "invalid":
        return "invalid"
    if status in ("absent", "not_recorded"):
        return "not_recorded"
    return "not_recorded"


def _md_prov_label(prov: dict[str, Any] | None) -> str:
    if not prov:
        return "not_recorded"
    source = _md_meta(str(prov.get("source", "")))
    field = _md_meta(str(prov.get("field", "")))
    if source == "checkpoint.json":
        return f"[checkpoint.json/{field}]"
    if source == "session.jsonl":
        return f"[session.jsonl seq={prov.get('seq')} {field}]"
    return f"[{source}]"


def _md_pointer_label(pointer: dict[str, Any]) -> str:
    source = pointer.get("source")
    if source == "checkpoint.json":
        return f"checkpoint.json/{pointer.get('field')}"
    if pointer.get("seq") is None:
        return f"{source}/{pointer.get('field')}"
    return f"{source}:{pointer.get('seq')}/{pointer.get('field')}"


def _sanitize_json_strings(value: Any) -> Any:
    """Redact/clean every string leaf before JSON encoding (never keys/numbers)."""
    if _is_str(value):
        return _clean_text(value)
    if isinstance(value, list):
        return [_sanitize_json_strings(item) for item in value]
    if isinstance(value, dict):
        return {key: _sanitize_json_strings(item) for key, item in value.items()}
    return value


def render_summary_json(summary: dict[str, Any]) -> str:
    """Render one compact JSON object plus newline.

    Every string leaf is redacted/cleaned before safe JSON encoding; applying a
    raw regex afterwards would corrupt JSON structure across field quotes/braces,
    so serialization deliberately performs no post-pass redaction.
    """
    safe_summary = _sanitize_json_strings(summary)
    return json.dumps(safe_summary, ensure_ascii=False, separators=(",", ":")) + "\n"


def render_summary_markdown(summary: dict[str, Any]) -> str:
    """Render bounded, per-field-redacted, Markdown/HTML-escaped human summary."""
    sid = _md_meta(str(summary.get("source", {}).get("session_id", "")))
    source = summary.get("source", {})
    journal = source.get("journal", {})
    checkpoint = source.get("checkpoint", {})
    lines: list[str] = [
        f"# Session summary `{sid}`",
        "",
        "> " + AUTHORITY_NOTE,
        (
            f"> Snapshot read_at={_md_meta(str(source.get('read_at', '')))} "
            f"staleness={_md_meta(str(source.get('staleness', '')))} "
            f"(source changed during read: {'yes' if source.get('source_changed_during_read') else 'no'}). "
            "No file was written unless -o was passed."
        ),
        "",
        "## Source",
        (
            f"- journal: session.jsonl sha256={_md_meta(str(journal.get('sha256', '')))} "
            f"bytes={journal.get('bytes')} physical_lines={journal.get('physical_lines')} "
            f"valid_records={journal.get('valid_records')} skipped_lines={journal.get('skipped_lines')} "
            f"blank_lines={journal.get('blank_lines')} utf8_replaced_lines={journal.get('utf8_replaced_lines')} "
            f"last_valid_seq={journal.get('last_valid_seq')}"
        ),
        (
            f"- checkpoint: checkpoint.json status={_md_meta(str(checkpoint.get('status', '')))} "
            f"version={checkpoint.get('version') if checkpoint.get('version') is not None else 'null'} "
            f"sha256={_md_meta(str(checkpoint.get('sha256') or 'null'))} "
            f"bytes={checkpoint.get('bytes') if checkpoint.get('bytes') is not None else 'null'} "
            f"error={_md_meta(str(checkpoint.get('error') or 'null'))}"
        ),
    ]

    goal = summary.get("goal", {})
    lines.append("## Goal (recorded, untrusted text)")
    if goal.get("status") == "present":
        gline = f"- {_md_escape(str(goal.get('value') or ''))} {_md_prov_label(goal.get('provenance'))}"
        alt = goal.get("alternate")
        if isinstance(alt, dict) and alt.get("status") == "present":
            gline += (
                f"; alternate: {_md_escape(str(alt.get('value') or ''))} "
                f"{_md_prov_label(alt.get('provenance'))}"
            )
        lines.append(gline)
    else:
        lines.append(f"- {_md_escape(str(goal.get('status', 'unknown')))} ({_md_escape(str(goal.get('reason') or 'no recorded goal'))})")

    state = summary.get("state", {})
    last_report = state.get("last_report", {})
    lines.append("## Last reported summary (model-reported, not fact)")
    summary_val = last_report.get("summary", {})
    if summary_val.get("status") == "present":
        seq = last_report.get("seq")
        lines.append(f"- {_md_escape(str(summary_val.get('value') or ''))} [session.jsonl seq={seq}]")
    else:
        lines.append(f"- {_md_value(summary_val)} ({_md_escape(str(summary_val.get('reason') or 'not recorded'))})")

    cp_state = state.get("checkpoint", {})
    lines.append("## Recorded state (last recorded, not live)")
    lines.append(f"- recorded_state: {_md_meta(str(state.get('recorded_state', 'unknown')))}")
    pending_val = cp_state.get("pending_questions", {})
    pending_count: Any = 0
    if pending_val.get("status") == "present" and isinstance(pending_val.get("value"), list):
        pending_count = len(pending_val["value"]) + next(
            (
                o.get("omitted_count", 0)
                for o in summary.get("omissions", [])
                if o.get("path") == "state.checkpoint.pending_questions"
            ),
            0,
        )
    lines.append(
        "- checkpoint: "
        f"finished={_md_value(cp_state.get('finished', {}))} "
        f"stop_reason={_md_value(cp_state.get('stop_reason', {}))} "
        f"aborted={_md_value(cp_state.get('aborted', {}))} "
        f"abort_effect={_md_value(cp_state.get('abort_effect', {}))} "
        f"phase={_md_value(cp_state.get('phase', {}))} "
        f"step={_md_value(cp_state.get('step', {}))} "
        f"write_seq={_md_value(cp_state.get('write_seq', {}))} "
        f"pending_questions={pending_count}"
    )
    if pending_val.get("status") == "present" and isinstance(pending_val.get("value"), list):
        pq_text = "; ".join(_md_escape(str(item)) for item in pending_val["value"]) or "none"
        lines.append(f"- pending questions: {pq_text}")
    else:
        lines.append(f"- pending questions: {_md_value(pending_val)}")
    if last_report.get("status") == "present":
        lines.append(
            f"- last report: finish_type={_md_meta(str(last_report.get('finish_type', 'unknown')))} "
            f"partial={_md_value(last_report.get('partial', {}))} "
            f"aborted={_md_value(last_report.get('aborted', {}))} "
            f"[seq={last_report.get('seq')}] stop_reason={_md_value(last_report.get('stop_reason', {}))}"
        )
    else:
        lines.append("- last report: not_recorded")
    in_flight = state.get("last_in_flight", {})
    entries = in_flight.get("entries") if isinstance(in_flight.get("entries"), list) else []
    if entries:
        for entry in entries:
            lines.append(
                "- last in-flight (recorded): "
                f"seq={entry.get('seq')} kind={_md_meta(str(entry.get('kind', '')))} "
                f"actor={_md_value(entry.get('actor', {}))} status={_md_value(entry.get('status', {}))} "
                f"tool={_md_value(entry.get('tool', {}))} step={_md_value(entry.get('step', {}))} "
                f"workspace_status={_md_value(entry.get('workspace_status', {}))} "
                f"effects_may_repeat={_md_value(entry.get('effects_may_repeat', {}))} "
                f"reason={_md_value(entry.get('reason', {}))}"
            )
        if in_flight.get("omitted_count"):
            lines.append(f"- last in-flight omitted: {in_flight.get('omitted_count')}")
    else:
        lines.append("- last in-flight (recorded): not_recorded")
    last_step = state.get("last_step", {})
    if last_step.get("status") == "present" and isinstance(last_step.get("value"), dict):
        lv = last_step["value"]
        lines.append(
            "- last step: "
            f"seq={lv.get('seq')} actor={_md_escape(str(lv.get('actor') if lv.get('actor') is not None else 'not_recorded'))} "
            f"step={lv.get('step') if lv.get('step') is not None else 'not_recorded'} "
            f"action={_md_escape(str(lv.get('action') if lv.get('action') is not None else 'not_recorded'))} "
            f"note={_md_escape(str(lv.get('note') if lv.get('note') is not None else 'not_recorded'))}"
        )
    else:
        lines.append(f"- last step: {_md_value(last_step)}")

    model = summary.get("model", {})
    observed = model.get("observed", {})
    route = model.get("route", {})
    if observed.get("status") == "present" and isinstance(observed.get("value"), dict):
        ov = observed["value"]
        obs_seq = (observed.get("provenance") or {}).get("seq")
        obs_text = (
            f"historical observed actual_model={_md_escape(str(ov.get('actual_model') or 'not_recorded'))} "
            f"requested={_md_escape(str(ov.get('requested_model') or 'not_recorded'))} "
            f"reason={_md_escape(str(ov.get('reason') if ov.get('reason') is not None else 'not_recorded'))} "
            f"[session.jsonl seq={obs_seq}]"
        )
    else:
        obs_text = f"{_md_value(observed)} ({_md_escape(str(observed.get('reason') or 'no explicit model record'))})"
    route_text = _md_value(route)
    route_label = ""
    if route.get("status") == "present":
        route_source = (route.get("provenance") or {}).get("source")
        route_label = f" [{_md_meta(str(route_source))}]" if route_source else ""
    lines.append("## Model and build")
    lines.append(
        f"- model: {obs_text}; route={route_text}{route_label}; not current model proof"
    )
    lines.append(f"- build: unknown ({_md_escape(BUILD_UNKNOWN_REASON)})")
    lines.append("## Acceptance")
    lines.append("- acceptance_history: not_recorded (finish/partial/aborted is not acceptance proof)")
    lines.append("## Redaction and limits")
    truncated = bool(summary.get("truncated"))
    lines.append(
        "- redaction: applied (safety.redact; "
        f"replacement=\"{REDACTION_REPLACEMENT}\"); truncated: {'yes' if truncated else 'no'}; "
        f"truncations: {len(summary.get('truncations', []))}; omissions: {len(summary.get('omissions', []))}"
    )
    lines.append(
        "- limits: "
        f"field_bytes={MAX_FIELD_BYTES} item_bytes={MAX_ITEM_BYTES} list_items={MAX_LIST_ITEMS} "
        f"output_bytes={MAX_OUTPUT_BYTES} checkpoint_bytes={MAX_CHECKPOINT_BYTES}"
    )
    for trunc in summary.get("truncations", []):
        lines.append(
            f"- truncation: {_md_meta(str(trunc.get('path', '')))} "
            f"original_bytes={trunc.get('original_bytes')} kept_bytes={trunc.get('kept_bytes')} "
            f"pointer={_md_meta(_md_pointer_label(trunc.get('pointer', {})))}"
        )
    for om in summary.get("omissions", []):
        lines.append(
            f"- omission: {_md_meta(str(om.get('path', '')))} omitted_count={om.get('omitted_count')} "
            f"pointer={_md_meta(_md_pointer_label(om.get('pointer', {})))}"
        )
    return "\n".join(lines) + "\n"


_ATTEMPTS: tuple[tuple[int, int, int], ...] = (
    (MAX_FIELD_BYTES, MAX_ITEM_BYTES, MAX_LIST_ITEMS),
    (512, 150, MAX_LIST_ITEMS),
    (256, 80, MAX_LIST_ITEMS),
    (128, 40, MAX_LIST_ITEMS),
    (64, 20, MAX_LIST_ITEMS),
    (32, 8, MAX_LIST_ITEMS),
    (16, 4, MAX_LIST_ITEMS),
    (8, 2, MAX_LIST_ITEMS),
    (4, 1, MAX_LIST_ITEMS),
    (0, 0, MAX_LIST_ITEMS),
    (512, 150, 4),
    (256, 80, 2),
    (128, 40, 1),
    (64, 20, 0),
    (32, 8, 0),
    (16, 4, 0),
    (8, 2, 0),
    (4, 1, 0),
    (0, 0, 0),
)


def build_summary_output(snapshot: SummarySnapshot, *, json_mode: bool = False) -> SummaryOutput:
    """Build the bounded summary and selected final rendered text.

    Both JSON and Markdown are kept at or below ``MAX_OUTPUT_BYTES``; if the first
    bounded projection does not fit, deterministic caps/omissions are applied with
    explicit truncation/omission pointers.  If even the minimal projection cannot
    fit, fail closed (never emit partial JSON/Markdown).
    """
    for field_cap, item_cap, list_cap in _ATTEMPTS:
        summary = build_summary(snapshot, field_cap=field_cap, item_cap=item_cap, list_cap=list_cap)
        json_text = render_summary_json(summary)
        md_text = render_summary_markdown(summary)
        if (
            len(json_text.encode("utf-8")) <= MAX_OUTPUT_BYTES
            and len(md_text.encode("utf-8")) <= MAX_OUTPUT_BYTES
        ):
            return SummaryOutput(
                summary=summary,
                text=json_text if json_mode else md_text,
                json_text=json_text,
                markdown_text=md_text,
                exit_code=snapshot.exit_code,
            )
    raise SummaryOutputTooLarge()


def summarize_session(
    base_dir: Path | str,
    session_id: str,
    *,
    json_mode: bool = False,
    read_at: str | None = None,
    max_checkpoint_bytes: int = MAX_CHECKPOINT_BYTES,
) -> SummaryOutput:
    """Convenience entry: safe snapshot + bounded render (no file writing)."""
    snapshot = read_session_snapshot(
        base_dir, session_id, read_at=read_at, max_checkpoint_bytes=max_checkpoint_bytes
    )
    return build_summary_output(snapshot, json_mode=json_mode)
