"""Deterministic crash recovery and tool intent tracking (H08-S09-01, B30).

Tracks tool execution intents with `(path, st_dev, st_ino, sha256, size)` file
evidence and execution status (`pending`, `running`, `completed`, `interrupted`,
`failed`).

On reopening an interrupted session:
- Blind auto-replay of in-flight/unconfirmed tool calls is strictly FORBIDDEN.
- An explicit `unknown_outcome` marker is injected for every unconfirmed intent.
- For an interrupted `edit`, safe versioned recovery verifies `(st_dev, st_ino)`
  identity and current file digest before applying or refusing on conflict.
"""

from __future__ import annotations

import stat
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .atomic_write import (
    atomic_write_bytes,
    file_identity,
    safe_open_read_bytes,
    sha256_bytes,
)
from .port import ToolError
from .session import VALID_TOOL_INTENT_STATUSES, Session, read_tool_intents, read_tool_write_bindings
from .write_journal import MAX_VERSION_BYTES, WriteJournal, WriteRecord

INFLIGHT_INTENT_STATUSES = frozenset({"pending", "running", "interrupted"})
UNKNOWN_OUTCOME_MARKER = "unknown_outcome"


@dataclass(frozen=True)
class FileEvidence:
    """Pre-action file identity and content digest for deterministic recovery."""

    path: str
    st_dev: int
    st_ino: int
    sha256: str
    size: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FileEvidence:
        if not isinstance(data, Mapping):
            raise ValueError("file_evidence must be a mapping")
        path = data.get("path")
        st_dev = data.get("st_dev")
        st_ino = data.get("st_ino")
        sha256 = data.get("sha256")
        size = data.get("size")
        if (
            not isinstance(path, str)
            or not path
            or type(st_dev) is not int
            or st_dev < 0
            or type(st_ino) is not int
            or st_ino < 0
            or not isinstance(sha256, str)
            or len(sha256) != 64
            or type(size) is not int
            or size < 0
        ):
            raise ValueError("invalid file_evidence fields")
        return cls(path=path, st_dev=st_dev, st_ino=st_ino, sha256=sha256, size=size)

    @classmethod
    def capture(
        cls,
        workspace: Path,
        rel_path: str,
        *,
        max_bytes: int = MAX_VERSION_BYTES,
    ) -> FileEvidence:
        raw, digest, st = safe_open_read_bytes(workspace, rel_path, max_bytes=max_bytes)
        return cls(
            path=rel_path,
            st_dev=int(st.st_dev),
            st_ino=int(st.st_ino),
            sha256=digest,
            size=len(raw),
        )


@dataclass(frozen=True)
class ToolIntentRecord:
    """Append-only tool intent state captured in `session.jsonl`."""

    intent_id: str
    tool: str
    status: str
    step: int = 0
    ts: str = ""
    args_summary: dict[str, Any] = field(default_factory=dict)
    file_evidence: FileEvidence | None = None
    expected_after_sha256: str | None = None
    outcome: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "kind": "tool_intent",
            "intent_id": self.intent_id,
            "tool": self.tool,
            "status": self.status,
            "step": self.step,
            "ts": self.ts or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        if self.args_summary:
            out["args_summary"] = dict(self.args_summary)
        if self.file_evidence is not None:
            out["file_evidence"] = self.file_evidence.to_dict()
        if self.expected_after_sha256 is not None:
            out["expected_after_sha256"] = self.expected_after_sha256
        if self.outcome is not None:
            out["outcome"] = self.outcome
        return out


@dataclass(frozen=True)
class CrashRecoveryReport:
    """Result of deterministic crash recovery when reopening an interrupted session."""

    session_id: str
    interrupted_intents: tuple[dict[str, Any], ...]
    injected_markers: tuple[dict[str, Any], ...]
    auto_replayed: tuple[str, ...] = ()
    reconciled_intents: tuple[dict[str, Any], ...] = ()

    @property
    def had_interrupted_intents(self) -> bool:
        return bool(self.interrupted_intents)


@dataclass(frozen=True)
class EditRecoveryResult:
    """Outcome of safe versioned merge/recovery for an interrupted edit."""

    status: str  # "applied" | "already_applied" | "conflict" | "refused"
    path: str
    reason: str
    current_sha256: str | None = None
    current_identity: tuple[int, int] | None = None


def latest_tool_intents(session_dir: Path) -> dict[str, dict[str, Any]]:
    """Collapse append-only `tool_intent` records by `intent_id` preserving evidence."""
    latest: dict[str, dict[str, Any]] = {}
    for row in read_tool_intents(session_dir):
        intent_id = row.get("intent_id")
        if not isinstance(intent_id, str) or not intent_id:
            continue
        prev = latest.get(intent_id)
        if prev is None:
            merged = dict(row)
        else:
            merged = dict(prev)
            for key, value in row.items():
                if value is not None or key not in merged:
                    merged[key] = value
            if "file_evidence" not in row and "file_evidence" in prev:
                merged["file_evidence"] = prev["file_evidence"]
        latest[intent_id] = merged
    return latest


def find_inflight_intents(session_dir: Path) -> list[dict[str, Any]]:
    """Return tool intents whose latest state is pending, running, or interrupted."""
    latest = latest_tool_intents(session_dir)
    return [
        intent
        for intent in latest.values()
        if intent.get("status") in INFLIGHT_INTENT_STATUSES
    ]


def build_unknown_outcome_marker(intent: Mapping[str, Any]) -> dict[str, Any]:
    """Construct an explicit `unknown_outcome` context marker (B30: no blind auto-replay)."""
    intent_id = str(intent.get("intent_id") or "")
    tool = str(intent.get("tool") or "unknown")
    prior_status = str(intent.get("status") or "interrupted")
    step = intent.get("step") if type(intent.get("step")) is int else 0
    return {
        "role": "system",
        "kind": UNKNOWN_OUTCOME_MARKER,
        "status": UNKNOWN_OUTCOME_MARKER,
        "intent_id": intent_id,
        "tool": tool,
        "prior_status": prior_status,
        "step": step,
        "auto_replay_forbidden": True,
        "content": (
            f"[crash_recovery:{UNKNOWN_OUTCOME_MARKER}] Tool call '{tool}' "
            f"(intent_id={intent_id}, step={step}, prior_status={prior_status}) was interrupted "
            f"before confirmation. Outcome is unknown; blind auto-replay is forbidden. "
            f"Inspect workspace state before retrying."
        ),
    }


def _verified_write(
    workspace: Path, intent: Mapping[str, Any], binding: Mapping[str, Any], receipts: Mapping[int, WriteRecord],
) -> bool:
    """A matching file alone cannot attribute a publication to this operation."""
    if intent.get("tool") not in ("intent:write", "intent:edit"):
        return False
    for key in ("attempt_id", "working_revision", "intent_id"):
        if not isinstance(intent.get(key), str) or not intent[key] or intent[key] != binding.get(key):
            return False
    seq = binding.get("write_seq")
    row = receipts.get(seq) if type(seq) is int else None
    if (type(intent.get("step")) is not int or type(binding.get("step")) is not int
            or row is None or not row.versioned or row.phase != "after" or not row.after_sha256
            or row.step != intent.get("step") or row.step != binding.get("step")
            or row.rel_path != binding.get("path") or row.after_sha256 != binding.get("expected_after_sha256")):
        return False
    if intent.get("expected_after_sha256", row.after_sha256) != row.after_sha256:
        return False
    evidence = intent.get("file_evidence")
    if evidence is not None and (not isinstance(evidence, Mapping) or evidence.get("path") != row.rel_path
                                 or evidence.get("sha256") != row.before_sha256):
        return False
    try:
        _, digest, info = safe_open_read_bytes(workspace, row.rel_path, max_bytes=MAX_VERSION_BYTES)
    except (ToolError, OSError, ValueError):
        return False
    return digest == row.after_sha256 and stat.S_IMODE(info.st_mode) & 0o777 == row.after_mode


def recover_interrupted_session(
    session: Session,
    *,
    record_recovery: bool = True,
    workspace: Path | None = None,
    journal: WriteJournal | None = None,
) -> CrashRecoveryReport:
    """Deterministically recover an interrupted session on reopen.

    - FORBIDS blind auto-replay of any in-flight/unconfirmed tool call (`auto_replayed` is always empty).
    - Reconciles a bound write only with a receipt and matching file; otherwise marks `unknown_outcome`.
    - Appends an `interrupted` + `unknown_outcome` journal record without mutating prior history.
    """
    inflight = find_inflight_intents(session.dir)
    markers: list[dict[str, Any]] = []
    recorded: list[dict[str, Any]] = []

    reconciled: list[dict[str, Any]] = []
    bindings: dict[str, dict[str, Any]] = {}
    receipts: dict[int, WriteRecord] = {}
    if inflight and workspace is not None and journal is not None:
        receipts = {row.write_seq: row for row in journal.records if row.phase == "after"}
        seen_sequences: set[int] = set()
        for binding in read_tool_write_bindings(session.dir):
            # Neither end of the binding may be ambiguous.
            seq = binding.get("write_seq")
            if type(seq) is int:
                if seq in seen_sequences:
                    receipts.pop(seq, None)
                seen_sequences.add(seq)
            key = binding.get("intent_id")
            if isinstance(key, str):
                bindings[key] = binding if key not in bindings else {}

    for intent in inflight:
        binding = bindings.get(intent["intent_id"])
        if binding and workspace is not None and _verified_write(workspace, intent, binding, receipts):
            result = {**intent, "status": "completed", "outcome": "reconciled_write",
                      "expected_after_sha256": binding["expected_after_sha256"]}
            if record_recovery:
                session.record_tool_intent(
                    intent_id=result["intent_id"], tool=result["tool"], step=result["step"],
                    attempt_id=result["attempt_id"], working_revision=result["working_revision"],
                    status=result["status"], outcome=result["outcome"], file_evidence=result.get("file_evidence"),
                    expected_after_sha256=result["expected_after_sha256"],
                )
            reconciled.append(result)
            continue
        marker = build_unknown_outcome_marker(intent)
        markers.append(marker)
        if record_recovery and not (
            intent.get("status") == "interrupted"
            and intent.get("outcome") == UNKNOWN_OUTCOME_MARKER
        ):
            session.record_tool_intent(
                intent_id=str(intent.get("intent_id") or ""),
                tool=str(intent.get("tool") or "unknown"),
                status="interrupted",
                step=intent.get("step") if type(intent.get("step")) is int else 0,
                attempt_id=intent.get("attempt_id"),
                working_revision=intent.get("working_revision"),
                file_evidence=intent.get("file_evidence"),
                args_summary=intent.get("args_summary") if isinstance(intent.get("args_summary"), dict) else None,
                expected_after_sha256=intent.get("expected_after_sha256"),
                outcome=UNKNOWN_OUTCOME_MARKER,
            )
        recorded.append({
            **intent,
            "status": "interrupted",
            "outcome": UNKNOWN_OUTCOME_MARKER,
        })

    return CrashRecoveryReport(
        session_id=session.id,
        interrupted_intents=tuple(recorded),
        injected_markers=tuple(markers),
        auto_replayed=(),
        reconciled_intents=tuple(reconciled),
    )


def recover_interrupted_edit(
    workspace: Path,
    intent: Mapping[str, Any],
    proposed_bytes: bytes,
    *,
    mode: int | None = None,
    max_bytes: int = MAX_VERSION_BYTES,
) -> EditRecoveryResult:
    """Safe versioned merge/recovery for an interrupted `edit` tool intent.

    Verifies BOTH `(st_dev, st_ino)` identity AND current file SHA-256 digest + size
    against the recorded `file_evidence` before applying `proposed_bytes`. Refuses on
    any conflict, symlink, missing evidence, or external modification.
    """
    raw_ev = intent.get("file_evidence")
    try:
        evidence = raw_ev if isinstance(raw_ev, FileEvidence) else FileEvidence.from_dict(raw_ev)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        return EditRecoveryResult(
            status="refused",
            path=str(raw_ev.get("path", "")) if isinstance(raw_ev, Mapping) else "",
            reason="missing_or_invalid_file_evidence",
        )

    ws = Path(workspace)
    expected_after = intent.get("expected_after_sha256")
    proposed_sha = sha256_bytes(proposed_bytes)
    target_sha = expected_after if isinstance(expected_after, str) and len(expected_after) == 64 else proposed_sha

    try:
        current_raw, current_digest, st = safe_open_read_bytes(ws, evidence.path, max_bytes=max_bytes)
    except ToolError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            return EditRecoveryResult(
                status="conflict",
                path=evidence.path,
                reason="file_missing",
            )
        return EditRecoveryResult(
            status="refused",
            path=evidence.path,
            reason=f"unsafe_target: {exc}",
        )

    current_dev_ino = (int(st.st_dev), int(st.st_ino))

    if current_digest == target_sha:
        return EditRecoveryResult(
            status="already_applied",
            path=evidence.path,
            reason="already_at_target",
            current_sha256=current_digest,
            current_identity=current_dev_ino,
        )

    if current_dev_ino != (evidence.st_dev, evidence.st_ino):
        return EditRecoveryResult(
            status="conflict",
            path=evidence.path,
            reason="inode_mismatch",
            current_sha256=current_digest,
            current_identity=current_dev_ino,
        )

    if current_digest != evidence.sha256 or len(current_raw) != evidence.size:
        return EditRecoveryResult(
            status="conflict",
            path=evidence.path,
            reason="digest_mismatch",
            current_sha256=current_digest,
            current_identity=current_dev_ino,
        )

    target_mode = (stat.S_IMODE(st.st_mode) & 0o777) if mode is None else (mode & 0o777)
    try:
        atomic_write_bytes(
            Path(evidence.path),
            proposed_bytes,
            workspace=ws,
            mode=target_mode,
            expected_base_sha256=evidence.sha256,
            expected_identity=file_identity(st),
            create_parents=False,
        )
    except (ToolError, OSError) as exc:
        return EditRecoveryResult(
            status="conflict",
            path=evidence.path,
            reason=f"atomic_write_conflict: {exc}",
            current_sha256=current_digest,
            current_identity=current_dev_ino,
        )

    return EditRecoveryResult(
        status="applied",
        path=evidence.path,
        reason="verified_and_applied",
        current_sha256=proposed_sha,
        current_identity=current_dev_ino,
    )


__all__ = [
    "CrashRecoveryReport",
    "EditRecoveryResult",
    "FileEvidence",
    "INFLIGHT_INTENT_STATUSES",
    "ToolIntentRecord",
    "UNKNOWN_OUTCOME_MARKER",
    "VALID_TOOL_INTENT_STATUSES",
    "build_unknown_outcome_marker",
    "find_inflight_intents",
    "latest_tool_intents",
    "recover_interrupted_edit",
    "recover_interrupted_session",
]
