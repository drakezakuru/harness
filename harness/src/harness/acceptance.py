"""S133-10: критерии приёмки с ревизиями.

``AcceptanceBoard`` — чистое состояние приёмки задачи:

* ``tool_result`` закрывается только успешным (``ok``) вызовом инструмента в текущей
  ревизии; старый или неуспешный вызов не закрывает критерий;
* ``check`` закрывается успешным ``VerificationRunner`` с тем же ``check_id`` в текущей
  ревизии;
* ``manual`` закрывается только явным подтверждением владельца, не текстом модели;
* ``steer`` владельца и замечание ревьюера повышают ревизию и переоткрывают все
  не-manual критерии;
* ``finish`` блокируется, пока есть обязательные ``open``/``blocked`` критерии;
  при исчерпании шагов/времени отчёт честно ``partial``.

События: ``acceptance.opened``, ``acceptance.closed``, ``acceptance.revision``,
``acceptance.finish_blocked``. Бюджетов по токенам/КБ нет (A20).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import stat
import subprocess
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TypeVar

from .safety import redact

KINDS: frozenset[str] = frozenset({"tool_result", "check", "manual"})
STATUSES: frozenset[str] = frozenset({"open", "met", "blocked"})
EVIDENCE_REF_KINDS: frozenset[str] = frozenset({"file", "commit", "text", "check"})
EVIDENCE_CHARS = 240
EventSink = Callable[[str, Mapping[str, Any]], None]
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_T = TypeVar("_T")


class AcceptanceError(ValueError):
    """Ошибка доски критериев: неизвестный ID, неверный kind/status, дубликат."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details)

    def __str__(self) -> str:
        if not self.details:
            return self.message
        facts = ", ".join(f"{key}={value!r}" for key, value in sorted(self.details.items()))
        return f"{self.message} ({facts})"


def _short_evidence(value: str) -> str:
    """Короткое доказательство для журнала/отчёта, всегда redacted."""
    text = redact(str(value or "")).strip()
    if len(text) > EVIDENCE_CHARS:
        text = text[: EVIDENCE_CHARS - 1] + "…"
    return text


def _check_id(text: str) -> str | None:
    raw = str(text or "").strip()
    lowered = raw.lower()
    if lowered.startswith("contains:"):
        # Маркер вывода проверки, а не отдельный check_id: годится любой успешный check.
        return None
    for prefix in ("check:", "tool:", "tool_result:", "action:", "manual:"):
        if lowered.startswith(prefix):
            if prefix != "check:":
                return None
            raw = raw[len(prefix):].strip()
            break
    token = re.split(r"[\s,;]+", raw, maxsplit=1)[0].strip() if raw else ""
    return token or None


@dataclass(frozen=True)
class EvidenceRef:
    """H08-S07-07: Structured reference to a verifiable workspace artifact."""

    kind: str
    ref: str
    fingerprint: str = ""
    excerpt: str = ""

    def __post_init__(self) -> None:
        if self.kind not in EVIDENCE_REF_KINDS:
            raise AcceptanceError(
                "invalid_evidence_ref",
                f"неизвестный kind доказательства: {self.kind!r}",
                kind=self.kind,
            )
        if not isinstance(self.ref, str) or not self.ref.strip():
            raise AcceptanceError("invalid_evidence_ref", "ref должен быть непустой строкой")
        if not isinstance(self.fingerprint, str):
            raise AcceptanceError("invalid_evidence_ref", "fingerprint должен быть строкой")
        object.__setattr__(self, "ref", self.ref.strip())
        object.__setattr__(self, "fingerprint", self.fingerprint.strip().lower())
        object.__setattr__(self, "excerpt", str(self.excerpt or ""))

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "kind": self.kind,
            "ref": self.ref,
            "fingerprint": self.fingerprint,
        }
        if self.excerpt:
            data["excerpt"] = _short_evidence(self.excerpt)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EvidenceRef:
        if not isinstance(data, Mapping):
            raise AcceptanceError("invalid_evidence_ref", "evidenceRef должен быть объектом")
        return cls(
            kind=str(data.get("kind", "")),
            ref=str(data.get("ref", "")),
            fingerprint=str(data.get("fingerprint", "")),
            excerpt=str(data.get("excerpt", "")),
        )


@dataclass(frozen=True)
class EvidenceRefVerification:
    """Outcome of verifying a single `EvidenceRef` against workspace artifacts."""

    ok: bool
    ref: EvidenceRef
    reason: str = ""
    actual_fingerprint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "ref": self.ref.to_dict(),
            "reason": self.reason,
            "actual_fingerprint": self.actual_fingerprint,
        }


def _resolve_workspace_file(workspace: Path | str, rel_path: str) -> tuple[Path | None, str]:
    """Resolve `rel_path` strictly inside `workspace`; reject traversal, symlinks, non-regular files."""
    if not rel_path or "\x00" in rel_path or rel_path.startswith("/") or "\\" in rel_path:
        return None, "invalid_path"
    ws_root = Path(workspace).resolve()
    candidate = ws_root / rel_path
    try:
        info = candidate.lstat()
    except FileNotFoundError:
        return None, "file_missing"
    except OSError:
        return None, "file_unreadable"
    if stat.S_ISLNK(info.st_mode):
        return None, "symlink_rejected"
    if not stat.S_ISREG(info.st_mode):
        return None, "not_regular_file"
    try:
        resolved = candidate.resolve()
    except OSError:
        return None, "file_unreadable"
    if not resolved.is_relative_to(ws_root):
        return None, "path_outside_workspace"
    return resolved, ""


def verify_evidence_ref(
    ref: EvidenceRef,
    *,
    workspace: Path | str | None = None,
    check_receipts: Mapping[str, str] | None = None,
    text_sources: Mapping[str, str] | None = None,
    git_timeout: float = 10.0,
) -> EvidenceRefVerification:
    """H08-S07-07: Fail-closed verification of a structured `EvidenceRef` against real artifacts."""
    if not isinstance(ref, EvidenceRef):
        raise AcceptanceError("invalid_evidence_ref", "ожидался объект EvidenceRef")

    if ref.kind == "file":
        if workspace is None:
            return EvidenceRefVerification(False, ref, "workspace_required")
        if not ref.fingerprint or _SHA256_RE.fullmatch(ref.fingerprint) is None:
            return EvidenceRefVerification(False, ref, "fingerprint_required")
        resolved, err = _resolve_workspace_file(workspace, ref.ref)
        if resolved is None:
            return EvidenceRefVerification(False, ref, err)
        try:
            actual = hashlib.sha256(resolved.read_bytes()).hexdigest()
        except OSError:
            return EvidenceRefVerification(False, ref, "file_unreadable")
        if not hmac.compare_digest(actual, ref.fingerprint):
            return EvidenceRefVerification(False, ref, "file_fingerprint_mismatch", actual)
        return EvidenceRefVerification(True, ref, "", actual)

    if ref.kind == "commit":
        if workspace is None:
            return EvidenceRefVerification(False, ref, "workspace_required")
        if ref.ref.startswith("-") or "\x00" in ref.ref or any(ch.isspace() for ch in ref.ref):
            return EvidenceRefVerification(False, ref, "invalid_commit_ref")
        try:
            proc = subprocess.run(
                ["git", "-C", str(workspace), "rev-parse", "--verify", f"{ref.ref}^{{commit}}"],
                shell=False,
                capture_output=True,
                text=True,
                timeout=git_timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return EvidenceRefVerification(False, ref, "git_unavailable")
        if proc.returncode != 0:
            return EvidenceRefVerification(False, ref, "commit_missing")
        actual = proc.stdout.strip().lower()
        if ref.fingerprint:
            if _HEX_SHA_RE.fullmatch(ref.fingerprint) is None:
                return EvidenceRefVerification(False, ref, "invalid_commit_fingerprint", actual)
            if not hmac.compare_digest(actual[: len(ref.fingerprint)], ref.fingerprint):
                return EvidenceRefVerification(False, ref, "commit_fingerprint_mismatch", actual)
        return EvidenceRefVerification(True, ref, "", actual)

    if ref.kind == "check":
        if not ref.fingerprint or _SHA256_RE.fullmatch(ref.fingerprint) is None:
            return EvidenceRefVerification(False, ref, "fingerprint_required")
        if check_receipts is None or ref.ref not in check_receipts:
            return EvidenceRefVerification(False, ref, "check_receipt_missing")
        actual = str(check_receipts[ref.ref]).strip().lower()
        if not hmac.compare_digest(actual, ref.fingerprint):
            return EvidenceRefVerification(False, ref, "check_receipt_mismatch", actual)
        return EvidenceRefVerification(True, ref, "", actual)

    if ref.kind == "text":
        if not ref.fingerprint or _SHA256_RE.fullmatch(ref.fingerprint) is None:
            return EvidenceRefVerification(False, ref, "fingerprint_required")
        if text_sources is not None and ref.ref in text_sources:
            source_text = str(text_sources[ref.ref])
        elif ref.excerpt:
            source_text = ref.excerpt
        else:
            source_text = ref.ref
        actual = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(actual, ref.fingerprint):
            return EvidenceRefVerification(False, ref, "text_fingerprint_mismatch", actual)
        return EvidenceRefVerification(True, ref, "", actual)

    return EvidenceRefVerification(False, ref, "unsupported_kind")


def verify_evidence_refs(
    refs: Iterable[EvidenceRef],
    *,
    workspace: Path | str | None = None,
    check_receipts: Mapping[str, str] | None = None,
    text_sources: Mapping[str, str] | None = None,
) -> tuple[bool, tuple[EvidenceRefVerification, ...]]:
    """Verify all `EvidenceRef` items fail-closed; returns `(all_ok, results)`."""
    results = tuple(
        verify_evidence_ref(
            item,
            workspace=workspace,
            check_receipts=check_receipts,
            text_sources=text_sources,
        )
        for item in refs
    )
    return all(res.ok for res in results), results


@dataclass(frozen=True)
class Evidence:
    """Одно доказательство: ревизия, источник, шаг/действие и короткая сводка."""

    revision: int
    kind: str
    summary: str = ""
    ok: bool = False
    step: int | None = None
    action: str | None = None
    check_id: str | None = None
    evidence_refs: tuple[EvidenceRef, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "revision": self.revision,
            "kind": self.kind,
            "summary": self.summary,
            "ok": self.ok,
            "step": self.step,
            "action": self.action,
            "check_id": self.check_id,
        }
        if self.evidence_refs:
            data["evidenceRefs"] = [item.to_dict() for item in self.evidence_refs]
        return data


@dataclass(frozen=True)
class Criterion:
    """Критерий приёмки; ``revision`` — ревизия, в которой он открыт/закрыт."""

    id: str
    text: str
    kind: str = "manual"
    required: bool = True
    revision: int = 0
    status: str = "open"
    evidence: tuple[Evidence, ...] = ()
    evidence_refs: tuple[EvidenceRef, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise AcceptanceError("invalid_criterion", "критерий без непустого id")
        if self.kind not in KINDS:
            raise AcceptanceError(
                "invalid_criterion", f"критерий {self.id}: неизвестный kind", id=self.id, kind=self.kind
            )
        if self.status not in STATUSES:
            raise AcceptanceError(
                "invalid_criterion",
                f"критерий {self.id}: неизвестный status",
                id=self.id,
                status=self.status,
            )
        if not isinstance(self.revision, int) or isinstance(self.revision, bool) or self.revision < 0:
            raise AcceptanceError(
                "invalid_criterion", f"критерий {self.id}: revision должен быть >= 0", id=self.id
            )

    @property
    def open(self) -> bool:
        return self.status in ("open", "blocked")

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "text": self.text,
            "kind": self.kind,
            "required": self.required,
            "revision": self.revision,
            "status": self.status,
            "evidence": [item.to_dict() for item in self.evidence],
        }
        if self.evidence_refs:
            data["evidenceRefs"] = [item.to_dict() for item in self.evidence_refs]
        return data


@dataclass(frozen=True)
class Blocker:
    """Обязательный незакрытый критерий, мешающий ``finish``."""

    id: str
    text: str
    kind: str
    status: str

    def to_dict(self) -> dict[str, str]:
        return {"id": self.id, "text": self.text, "kind": self.kind, "status": self.status}


@dataclass(frozen=True)
class FinishGate:
    """Решение по ``finish``: можно ли завершать и что именно мешает."""

    allowed: bool
    blockers: tuple[Blocker, ...]
    observation: str

    @property
    def blocker_ids(self) -> tuple[str, ...]:
        return tuple(blocker.id for blocker in self.blockers)


class AcceptanceBoard:
    """Ревизионная доска критериев; мутации только методами, состояние сериализуемо."""

    def __init__(
        self,
        criteria: Iterable[Criterion],
        *,
        revision: int | None = None,
        emit: EventSink | None = None,
        max_stagnant_cycles: int = 3,
    ) -> None:
        items = tuple(criteria)
        ids = [criterion.id for criterion in items]
        duplicates = sorted({item for item in ids if ids.count(item) > 1})
        if duplicates:
            raise AcceptanceError(
                "duplicate_criterion", "дублирующиеся id критериев", ids=tuple(duplicates)
            )
        if isinstance(revision, int) and not isinstance(revision, bool) and revision < 0:
            raise AcceptanceError("invalid_revision", "revision должен быть >= 0", revision=revision)
        if isinstance(max_stagnant_cycles, bool) or not isinstance(max_stagnant_cycles, int) or max_stagnant_cycles < 1:
            raise AcceptanceError("invalid_stagnation_limit", "max_stagnant_cycles должен быть >= 1")
        self._criteria: dict[str, Criterion] = {criterion.id: criterion for criterion in items}
        floor = max((criterion.revision for criterion in items), default=0)
        self._revision = max(int(revision or 0), floor)
        self._emit_sink = emit
        self._events: list[tuple[str, dict[str, Any]]] = []
        self._last_review_fingerprint: str = ""
        self._stagnant_cycles: int = 0
        self._max_stagnant_cycles: int = max_stagnant_cycles
        self._stagnation = StagnationDetector4(fingerprint_threshold=max_stagnant_cycles + 1)
        self._stagnation_patterns: tuple[str, ...] = ()
        for criterion in items:
            if criterion.status == "open":
                self._emit(
                    "acceptance.opened",
                    id=criterion.id,
                    kind=criterion.kind,
                    revision=self._revision,
                )

    # --- чтение -----------------------------------------------------------------------------------------
    @property
    def revision(self) -> int:
        return self._revision

    @property
    def criteria(self) -> tuple[Criterion, ...]:
        return tuple(self._criteria.values())

    @property
    def events(self) -> tuple[tuple[str, dict[str, Any]], ...]:
        return tuple(self._events)

    def __len__(self) -> int:
        return len(self._criteria)

    def get(self, criterion_id: str) -> Criterion:
        criterion = self._criteria.get(criterion_id)
        if criterion is None:
            raise AcceptanceError(
                "unknown_criterion", f"нет критерия {criterion_id}", id=criterion_id
            )
        return criterion

    def blocking_criteria(self) -> tuple[Criterion, ...]:
        return tuple(
            criterion
            for criterion in self._criteria.values()
            if criterion.required and criterion.open
        )

    @property
    def can_finish(self) -> bool:
        return not self.blocking_criteria()

    @property
    def stagnant_cycles(self) -> int:
        return self._stagnant_cycles

    @property
    def stagnantCycles(self) -> int:
        return self._stagnant_cycles

    @property
    def last_review_fingerprint(self) -> str:
        return self._last_review_fingerprint

    @property
    def reviewFingerprint(self) -> str:
        return self.review_fingerprint()

    @property
    def is_stagnant(self) -> bool:
        return bool(self._stagnation_patterns) or self._stagnant_cycles >= self._max_stagnant_cycles

    def review_fingerprint(self, *, findings: Iterable[Any] = ()) -> str:
        """H08-S07-08: Deterministic SHA-256 fingerprint of open AcceptanceBoard defects."""
        open_defects = [
            {
                "id": criterion.id,
                "kind": criterion.kind,
                "status": criterion.status,
                "required": criterion.required,
                "text": criterion.text,
            }
            for criterion in sorted(self._criteria.values(), key=lambda c: c.id)
            if criterion.open
        ]
        norm_findings = sorted(
            str(item).strip() for item in findings if str(item).strip()
        )
        if not open_defects and not norm_findings:
            return ""
        payload = json.dumps(
            {"defects": open_defects, "findings": norm_findings},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def record_review_cycle(self, *, findings: Iterable[Any] = ()) -> dict[str, Any]:
        """H08-S07-08: Record a review cycle and update stagnation counters by defect SHA-256."""
        fp = self.review_fingerprint(findings=findings)
        verdict = self._stagnation.record_cycle(
            defect_fingerprint=fp,
            open_count=sum(c.open for c in self._criteria.values()),
            met_count=sum(c.status == "met" for c in self._criteria.values()),
            criterion_statuses={c.id: c.status for c in self._criteria.values()},
        )
        self._last_review_fingerprint = fp
        self._stagnant_cycles = max(0, self._stagnation.fingerprint_streak - 1)
        self._stagnation_patterns = verdict.patterns
        stagnated = self.is_stagnant
        if stagnated:
            self._emit(
                "acceptance.stagnant",
                revision=self._revision,
                review_fingerprint=fp,
                reviewFingerprint=fp,
                stagnant_cycles=self._stagnant_cycles,
                stagnantCycles=self._stagnant_cycles,
            )
        return {
            "review_fingerprint": fp,
            "reviewFingerprint": fp,
            "stagnant_cycles": self._stagnant_cycles,
            "stagnantCycles": self._stagnant_cycles,
            "stagnated": stagnated,
        }

    # --- служебное --------------------------------------------------------------------------------------
    def _emit(self, name: str, **payload: Any) -> None:
        self._events.append((name, dict(payload)))
        if self._emit_sink is not None:
            self._emit_sink(name, dict(payload))

    def _require(self, criterion_id: str, kind: str) -> Criterion:
        criterion = self.get(criterion_id)
        if criterion.kind != kind:
            raise AcceptanceError(
                "criterion_kind_mismatch",
                f"критерий {criterion_id}: ожидался kind={kind}, фактический {criterion.kind}",
                id=criterion_id,
                expected=kind,
                actual=criterion.kind,
            )
        return criterion

    def _store(self, criterion: Criterion) -> None:
        self._criteria[criterion.id] = criterion

    def _append_evidence(self, criterion_id: str, evidence: Evidence) -> None:
        criterion = self.get(criterion_id)
        self._store(replace(criterion, evidence=(*criterion.evidence, evidence)))

    def _close(self, criterion_id: str) -> bool:
        criterion = self.get(criterion_id)
        if criterion.status == "met" and criterion.revision == self._revision:
            return False
        self._store(
            replace(criterion, status="met", revision=self._revision)
        )
        self._emit(
            "acceptance.closed",
            id=criterion_id,
            kind=criterion.kind,
            revision=self._revision,
        )
        return True

    def _current(self, revision: int | None) -> bool:
        return revision is None or int(revision) == self._revision

    def _reopen_non_manual(self, reason: str, *, detail: str | None = None) -> tuple[str, ...]:
        reopened: list[str] = []
        for criterion in list(self._criteria.values()):
            if criterion.kind == "manual":
                continue
            if criterion.status != "open" or criterion.revision != self._revision:
                reopened.append(criterion.id)
            self._store(
                replace(criterion, status="open", revision=self._revision)
            )
        payload: dict[str, Any] = {
            "reason": reason,
            "revision": self._revision,
            "reopened": tuple(reopened),
        }
        if detail is not None and detail != reason:
            payload["detail"] = detail
        self._emit("acceptance.revision", **payload)
        return tuple(reopened)

    def _verify_and_attach_refs(
        self,
        criterion_id: str,
        refs: Iterable[EvidenceRef],
        *,
        workspace: Path | str | None = None,
        check_receipts: Mapping[str, str] | None = None,
        text_sources: Mapping[str, str] | None = None,
    ) -> tuple[bool, tuple[EvidenceRef, ...], tuple[EvidenceRefVerification, ...]]:
        ref_tuple = tuple(refs)
        if not ref_tuple:
            return True, (), ()
        all_ok, results = verify_evidence_refs(
            ref_tuple,
            workspace=workspace,
            check_receipts=check_receipts,
            text_sources=text_sources,
        )
        if not all_ok:
            failed = [res.to_dict() for res in results if not res.ok]
            self._emit(
                "acceptance.evidence_rejected",
                id=criterion_id,
                revision=self._revision,
                failed=failed,
            )
            return False, ref_tuple, results
        criterion = self.get(criterion_id)
        merged_refs = (*criterion.evidence_refs, *ref_tuple)
        self._store(replace(criterion, evidence_refs=merged_refs))
        return True, ref_tuple, results

    def attach_evidence_refs(
        self,
        criterion_id: str,
        refs: Iterable[EvidenceRef],
        *,
        workspace: Path | str | None = None,
        check_receipts: Mapping[str, str] | None = None,
        text_sources: Mapping[str, str] | None = None,
        strict: bool = True,
    ) -> tuple[EvidenceRefVerification, ...]:
        """H08-S07-07: Verify and attach structured `EvidenceRef` items to a criterion (fail-closed)."""
        self.get(criterion_id)
        all_ok, _, results = self._verify_and_attach_refs(
            criterion_id,
            refs,
            workspace=workspace,
            check_receipts=check_receipts,
            text_sources=text_sources,
        )
        if strict and not all_ok:
            reasons = [res.reason for res in results if not res.ok]
            raise AcceptanceError(
                "evidence_ref_invalid",
                f"критерий {criterion_id}: неверные или устаревшие evidenceRefs ({', '.join(reasons)})",
                id=criterion_id,
                reasons=tuple(reasons),
            )
        return results

    def verify_all_evidence_refs(
        self,
        *,
        workspace: Path | str | None = None,
        check_receipts: Mapping[str, str] | None = None,
        text_sources: Mapping[str, str] | None = None,
    ) -> dict[str, tuple[EvidenceRefVerification, ...]]:
        """Re-verify all attached `evidenceRefs` on every criterion against current workspace artifacts."""
        report: dict[str, tuple[EvidenceRefVerification, ...]] = {}
        for criterion in self._criteria.values():
            if not criterion.evidence_refs:
                continue
            _, results = verify_evidence_refs(
                criterion.evidence_refs,
                workspace=workspace,
                check_receipts=check_receipts,
                text_sources=text_sources,
            )
            report[criterion.id] = results
        return report

    # --- закрытие критериев -----------------------------------------------------------------------------
    def record_tool_result(
        self,
        criterion_id: str,
        *,
        ok: bool,
        step: int | None = None,
        action: str | None = None,
        evidence: str = "",
        revision: int | None = None,
        evidence_refs: Iterable[EvidenceRef] = (),
        workspace: Path | str | None = None,
        check_receipts: Mapping[str, str] | None = None,
        text_sources: Mapping[str, str] | None = None,
    ) -> bool:
        """Успешный tool-вызов в текущей ревизии закрывает ``tool_result``; иначе — нет."""
        self._require(criterion_id, "tool_result")
        current = self._current(revision)
        attempt_revision = self._revision if revision is None else int(revision)
        refs_ok, ref_tuple, _ = self._verify_and_attach_refs(
            criterion_id,
            evidence_refs,
            workspace=workspace,
            check_receipts=check_receipts,
            text_sources=text_sources,
        )
        self._append_evidence(
            criterion_id,
            Evidence(
                revision=attempt_revision,
                kind="tool_result",
                summary=_short_evidence(evidence),
                ok=bool(ok) and current and refs_ok,
                step=step,
                action=action,
                evidence_refs=ref_tuple if refs_ok else (),
            ),
        )
        if not ok or not current or not refs_ok:
            return False
        criterion = self.get(criterion_id)
        if criterion.revision != self._revision:
            return False
        self._close(criterion_id)
        return True

    def record_check(
        self,
        criterion_id: str,
        *,
        passed: bool,
        check_id: str | None = None,
        step: int | None = None,
        evidence: str = "",
        revision: int | None = None,
        evidence_refs: Iterable[EvidenceRef] = (),
        workspace: Path | str | None = None,
        check_receipts: Mapping[str, str] | None = None,
        text_sources: Mapping[str, str] | None = None,
    ) -> bool:
        """Успешная проверка с тем же ``check_id`` в текущей ревизии закрывает ``check``."""
        criterion = self._require(criterion_id, "check")
        expected = _check_id(criterion.text)
        current = self._current(revision)
        matched = check_id is None or expected is None or str(check_id) == expected
        attempt_revision = self._revision if revision is None else int(revision)
        refs_ok, ref_tuple, _ = self._verify_and_attach_refs(
            criterion_id,
            evidence_refs,
            workspace=workspace,
            check_receipts=check_receipts,
            text_sources=text_sources,
        )
        self._append_evidence(
            criterion_id,
            Evidence(
                revision=attempt_revision,
                kind="check",
                summary=_short_evidence(evidence)
                or (f"{check_id or expected or 'check'}: {'pass' if passed else 'fail'}"),
                ok=bool(passed) and current and matched and refs_ok,
                step=step,
                check_id=str(check_id) if check_id is not None else expected,
                evidence_refs=ref_tuple if refs_ok else (),
            ),
        )
        if not passed or not current or not matched or not refs_ok:
            return False
        if criterion.revision != self._revision:
            return False
        self._close(criterion_id)
        return True

    def confirm_manual(
        self,
        criterion_id: str,
        *,
        evidence: str,
        step: int | None = None,
        evidence_refs: Iterable[EvidenceRef] = (),
        workspace: Path | str | None = None,
        check_receipts: Mapping[str, str] | None = None,
        text_sources: Mapping[str, str] | None = None,
    ) -> bool:
        """Явное подтверждение владельца; текст модели этот путь не вызывает."""
        criterion = self._require(criterion_id, "manual")
        refs_ok, ref_tuple, _ = self._verify_and_attach_refs(
            criterion_id,
            evidence_refs,
            workspace=workspace,
            check_receipts=check_receipts,
            text_sources=text_sources,
        )
        self._append_evidence(
            criterion_id,
            Evidence(
                revision=self._revision,
                kind="manual",
                summary=_short_evidence(evidence),
                ok=refs_ok,
                step=step,
                evidence_refs=ref_tuple if refs_ok else (),
            ),
        )
        if not refs_ok:
            return False
        criterion = self.get(criterion_id)
        if criterion.revision != self._revision:
            self._store(
                replace(criterion, status="open", revision=self._revision)
            )
        self._close(criterion_id)
        return True

    def mark_blocked(self, criterion_id: str, reason: str) -> None:
        criterion = self.get(criterion_id)
        self._append_evidence(
            criterion_id,
            Evidence(
                revision=self._revision,
                kind="blocked",
                summary=_short_evidence(reason),
                ok=False,
            ),
        )
        self._store(replace(criterion, status="blocked", revision=self._revision))

    def unblock(self, criterion_id: str) -> None:
        criterion = self.get(criterion_id)
        if criterion.status == "blocked":
            self._store(replace(criterion, status="open", revision=self._revision))

    def observe_text(self, text: str, *, step: int | None = None) -> tuple[str, ...]:
        """Записать текст модели как недоказательство: статусы не меняются."""
        summary = _short_evidence(text)
        for criterion in list(self._criteria.values()):
            if criterion.status == "met":
                continue
            self._append_evidence(
                criterion.id,
                Evidence(
                    revision=self._revision,
                    kind="model_text",
                    summary=summary,
                    ok=False,
                    step=step,
                ),
            )
        return tuple(blocker.id for blocker in self.blocking_criteria())

    # --- ревизии ----------------------------------------------------------------------------------------
    def apply_steer(self, *, reason: str = "steer") -> int:
        """Steer владельца: +1 ревизия и переоткрытие всех не-manual критериев."""
        self._revision += 1
        self._reopen_non_manual("steer", detail=reason)
        return self._revision

    def apply_reviewer(self, report: Any) -> bool:
        """``ChildReport`` reviewer с ``verdict != pass`` и findings повышает ревизию."""
        role, verdict, findings = _review_fields(report)
        if role != "reviewer":
            return False
        normalized = (verdict or "").strip().lower()
        if normalized == "pass" or not findings:
            return False
        self._revision += 1
        self._reopen_non_manual("reviewer")
        finding_items = (findings,) if isinstance(findings, str) else tuple(findings)
        self.record_review_cycle(findings=finding_items)
        return True

    def apply_post_review_diff(
        self,
        changed_files: Iterable[str],
        *,
        task_files: Iterable[str] = (),
        test_files: Iterable[str] = (),
        criterion_files: Mapping[str, Iterable[str]] | None = None,
    ) -> ReviewImpact:
        """H08-S08-03: Evaluate post-review diff and reopen affected non-manual criteria."""
        return evaluate_review_impact(
            changed_files,
            task_files=task_files,
            test_files=test_files,
            board=self,
            criterion_files=criterion_files,
        )

    # --- finish и отчёт ---------------------------------------------------------------------------------
    def finish_gate(
        self,
        *,
        workspace: Path | str | None = None,
        check_receipts: Mapping[str, str] | None = None,
        text_sources: Mapping[str, str] | None = None,
    ) -> FinishGate:
        """Разрешить finish только без обязательных open/blocked критериев (и валидных evidenceRefs)."""
        if workspace is not None or check_receipts is not None or text_sources is not None:
            for criterion in list(self._criteria.values()):
                if criterion.required and criterion.status == "met" and criterion.evidence_refs:
                    all_ok, results = verify_evidence_refs(
                        criterion.evidence_refs,
                        workspace=workspace,
                        check_receipts=check_receipts,
                        text_sources=text_sources,
                    )
                    if not all_ok:
                        self._store(replace(criterion, status="open", revision=self._revision))
                        self._emit(
                            "acceptance.evidence_rejected",
                            id=criterion.id,
                            revision=self._revision,
                            failed=[res.to_dict() for res in results if not res.ok],
                        )
        blockers = tuple(
            Blocker(criterion.id, criterion.text, criterion.kind, criterion.status)
            for criterion in self.blocking_criteria()
        )
        if not blockers:
            return FinishGate(True, (), "")
        proof = {
            "tool_result": "успешный вызов инструмента в текущей ревизии",
            "check": "успешный VerificationRunner с этим check_id",
            "manual": "подтверждение владельца",
        }
        parts = [
            f"{blocker.id} ({blocker.kind}, {blocker.status}): {redact(blocker.text)}; "
            f"нужно — {proof.get(blocker.kind, 'доказательство')}"
            for blocker in blockers
        ]
        observation = (
            "finish заблокирован: закройте критерии приёмки и приложите доказательство — "
            + "; ".join(parts)
        )
        self._emit(
            "acceptance.finish_blocked",
            revision=self._revision,
            blockers=tuple(blocker.to_dict() for blocker in blockers),
        )
        return FinishGate(False, blockers, observation)

    def report(self) -> dict[str, Any]:
        """Машинный отчёт ``{revision, met, open, blocked}`` — счётчики по статусам."""
        met = sum(1 for criterion in self._criteria.values() if criterion.status == "met")
        open_count = sum(1 for criterion in self._criteria.values() if criterion.status == "open")
        blocked = sum(1 for criterion in self._criteria.values() if criterion.status == "blocked")
        return {
            "revision": self._revision,
            "met": met,
            "open": open_count,
            "blocked": blocked,
        }

    def detail(self) -> dict[str, Any]:
        """Расширенный отчёт: статус, блокеры и построчные критерии для PLAN-RUN.md."""
        blockers = self.blocking_criteria()
        base = self.report()
        base.update(
            {
                "status": "complete" if not blockers else "partial",
                "blockers": tuple(blocker.id for blocker in blockers),
                "criteria": [
                    {
                        "id": criterion.id,
                        "kind": criterion.kind,
                        "required": criterion.required,
                        "revision": criterion.revision,
                        "status": criterion.status,
                        "evidence": len(criterion.evidence),
                    }
                    for criterion in self._criteria.values()
                ],
            }
        )
        return base

    # --- checkpoint/restore -----------------------------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema": 1,
            "revision": self._revision,
            "criteria": [criterion.to_dict() for criterion in self._criteria.values()],
        }
        if self._last_review_fingerprint or self._stagnant_cycles:
            data["review_fingerprint"] = self._last_review_fingerprint
            data["reviewFingerprint"] = self._last_review_fingerprint
            data["stagnant_cycles"] = self._stagnant_cycles
            data["stagnantCycles"] = self._stagnant_cycles
        return data

    @classmethod
    def from_dict(
        cls, data: Mapping[str, Any], *, emit: EventSink | None = None
    ) -> AcceptanceBoard:
        if not isinstance(data, Mapping):
            raise AcceptanceError("invalid_state", "состояние AcceptanceBoard должно быть объектом")
        criteria: list[Criterion] = []
        for raw in data.get("criteria", ()):
            if not isinstance(raw, Mapping):
                raise AcceptanceError("invalid_state", "критерий должен быть объектом")
            evidence = tuple(
                Evidence(
                    revision=int(item.get("revision", 0)),
                    kind=str(item.get("kind", "")),
                    summary=str(item.get("summary", "")),
                    ok=bool(item.get("ok", False)),
                    step=item.get("step"),
                    action=item.get("action"),
                    check_id=item.get("check_id"),
                    evidence_refs=tuple(
                        EvidenceRef.from_dict(ref_item)
                        for ref_item in (item.get("evidenceRefs") or item.get("evidence_refs") or ())
                        if isinstance(ref_item, Mapping)
                    ),
                )
                for item in raw.get("evidence", ())
                if isinstance(item, Mapping)
            )
            criterion_refs = tuple(
                EvidenceRef.from_dict(ref_item)
                for ref_item in (raw.get("evidenceRefs") or raw.get("evidence_refs") or ())
                if isinstance(ref_item, Mapping)
            )
            criteria.append(
                Criterion(
                    id=str(raw.get("id", "")),
                    text=str(raw.get("text", "")),
                    kind=str(raw.get("kind", "manual")),
                    required=bool(raw.get("required", True)),
                    revision=int(raw.get("revision", 0)),
                    status=str(raw.get("status", "open")),
                    evidence=evidence,
                    evidence_refs=criterion_refs,
                )
            )
        revision = data.get("revision")
        board = cls(
            criteria,
            revision=int(revision) if isinstance(revision, int) and not isinstance(revision, bool) else None,
            emit=emit,
        )
        fp = data.get("review_fingerprint") or data.get("reviewFingerprint") or ""
        if isinstance(fp, str):
            board._last_review_fingerprint = fp
        cycles = data.get("stagnant_cycles", data.get("stagnantCycles", 0))
        if isinstance(cycles, int) and not isinstance(cycles, bool) and cycles >= 0:
            board._stagnant_cycles = cycles
        if board._last_review_fingerprint:
            board._stagnation.restore_fingerprint(board._last_review_fingerprint, board._stagnant_cycles + 1)
        return board


def _report_payload(report: Any) -> Mapping[str, Any]:
    payload = getattr(report, "report", None)
    if payload is None and isinstance(report, Mapping):
        payload = report.get("report")
    if isinstance(payload, str) and payload.strip():
        try:
            loaded = json.loads(payload)
        except (TypeError, ValueError):
            return {}
        return loaded if isinstance(loaded, Mapping) else {}
    return payload if isinstance(payload, Mapping) else {}


def _review_fields(report: Any) -> tuple[str, str, Any]:
    """Достать role/verdict/findings из ``ChildReport``, словаря или их payload."""
    if isinstance(report, Mapping):
        role = report.get("role", "")
        verdict = report.get("verdict", "")
        findings = report.get("findings")
    else:
        role = getattr(report, "role", "")
        verdict = getattr(report, "verdict", "")
        findings = getattr(report, "findings", None)
    payload = _report_payload(report)
    if payload:
        verdict = payload.get("verdict", verdict)
        findings = payload.get("findings", findings)
    role_text = str(role or "").strip()
    verdict_text = str(verdict or "").strip()
    if isinstance(findings, str):
        findings_text: Any = findings.strip()
    else:
        findings_text = findings
    return role_text, verdict_text, findings_text


# --- H08-S10-02: one-shot completion-gate before `finish` (tasks without formal WORK checklist) -------

_EDIT_CLAIM_RE = re.compile(
    r"(?<!не\s)(?<!not\s)(?<!didn't\s)(?<!did not\s)\b("
    r"исправил(?:[аои])?|исправлено|отредактировал(?:[аои])?|отредактировано|"
    r"вн[её]с\s+правк(?:у|и)|обновил(?:[аои])?\s+(?:файл|код)|изменил(?:[аои])?\s+(?:файл|код)|"
    r"fixed|edited|patched|modified\s+(?:the\s+)?(?:file|code)|updated\s+(?:the\s+)?(?:file|code)"
    r")\b",
    re.IGNORECASE,
)

_TEST_CLAIM_RE = re.compile(
    r"(?<!не\s)(?<!not\s)(?<!didn't\s)(?<!did not\s)\b("
    r"тесты\s+(?:прошли|пройдены|успешн\w+|зелён\w+|зелен\w+)|"
    r"тест\s+(?:прошёл|прошел|пройден)|"
    r"проверил(?:[аои])?\s+тестами|"
    r"tests?\s+(?:passed|pass|are\s+green|succeeded)|"
    r"all\s+tests?\s+(?:passed|pass|green)|"
    r"pytest\s+(?:passed|ok|green)|"
    r"test\s+suite\s+passed"
    r")\b",
    re.IGNORECASE,
)

_EDIT_ACTIONS = frozenset({"write", "edit", "str_replace", "edit_hashlines"})
_TEST_ACTIONS = frozenset({"test", "pytest", "verify", "check", "run_tests", "run_check"})
_TEST_OBS_RE = re.compile(
    r"\b(?:pytest|unittest|\d+\s+passed|ran\s+\d+\s+tests?)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class CompletionGateVerdict:
    """Result of one-shot completion-gate evaluation before `finish`."""

    allowed: bool
    claims: tuple[str, ...]
    missing_evidence: tuple[str, ...]
    observation: str
    bypassed_after_oneshot: bool = False


def extract_finish_claims(summary: str) -> tuple[str, ...]:
    """Detect concrete edit/test completion claims in a model finish summary."""
    text = str(summary or "").strip()
    if not text:
        return ()
    claims: list[str] = []
    if _EDIT_CLAIM_RE.search(text):
        claims.append("edit")
    if _TEST_CLAIM_RE.search(text):
        claims.append("test")
    return tuple(claims)


def evaluate_completion_gate(
    summary: str,
    *,
    has_edit_evidence: bool,
    has_test_evidence: bool,
    already_triggered: bool = False,
    limitations: str = "",
) -> CompletionGateVerdict:
    """H08-S10-02: Evaluate model finish claims against recorded session evidence (one-shot)."""
    if already_triggered:
        return CompletionGateVerdict(
            allowed=True,
            claims=(),
            missing_evidence=(),
            observation="",
            bypassed_after_oneshot=True,
        )
    claims = extract_finish_claims(summary)
    if not claims:
        return CompletionGateVerdict(
            allowed=True,
            claims=(),
            missing_evidence=(),
            observation="",
        )
    missing: list[str] = []
    if "edit" in claims and not has_edit_evidence:
        missing.append("edit")
    if "test" in claims and not has_test_evidence:
        missing.append("test")
    if not missing:
        return CompletionGateVerdict(
            allowed=True,
            claims=claims,
            missing_evidence=(),
            observation="",
        )

    reasons: list[str] = []
    if "edit" in missing:
        reasons.append(
            "в summary заявлены правки (исправил/edited/fixed), но в сессии нет успешного вызова write/edit"
        )
    if "test" in missing:
        reasons.append(
            "в summary заявлено прохождение тестов (тесты прошли/tests passed), но в сессии нет успешного запуска тестов/проверок"
        )
    observation = (
        "[completion-gate] finish отложен (однократная проверка): "
        + "; ".join(reasons)
        + ". Выполни недостающее действие или честно скорректируй summary/limitations и повтори finish."
    )
    return CompletionGateVerdict(
        allowed=False,
        claims=claims,
        missing_evidence=tuple(missing),
        observation=observation,
    )


class CompletionGate:
    """One-shot completion-gate tracker for sessions without a formal WORK checklist."""

    def __init__(self) -> None:
        self._edit_calls = 0
        self._test_calls = 0
        self._triggered = False

    @property
    def triggered(self) -> bool:
        return self._triggered

    @property
    def has_edit_evidence(self) -> bool:
        return self._edit_calls > 0

    @property
    def has_test_evidence(self) -> bool:
        return self._test_calls > 0

    def record_edit(self) -> None:
        self._edit_calls += 1

    def record_test(self) -> None:
        self._test_calls += 1

    def record_tool_call(
        self,
        action: str,
        *,
        ok: bool,
        params: Mapping[str, Any] | None = None,
        observation: str = "",
    ) -> None:
        if not ok:
            return
        name = str(action or "").strip().lower()
        if name in _EDIT_ACTIONS:
            self._edit_calls += 1
        if name in _TEST_ACTIONS:
            self._test_calls += 1
            return
        if name in ("mcp", "project_command", "command") and params:
            joined = " ".join(str(v) for v in params.values())
            if _TEST_OBS_RE.search(joined) or (observation and _TEST_OBS_RE.search(observation)):
                self._test_calls += 1

    def check_finish(self, summary: str, *, limitations: str = "") -> CompletionGateVerdict:
        verdict = evaluate_completion_gate(
            summary,
            has_edit_evidence=self.has_edit_evidence,
            has_test_evidence=self.has_test_evidence,
            already_triggered=self._triggered,
            limitations=limitations,
        )
        if not verdict.allowed:
            self._triggered = True
        return verdict

    def to_dict(self) -> dict[str, Any]:
        return {
            "edit_calls": self._edit_calls,
            "test_calls": self._test_calls,
            "triggered": self._triggered,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> CompletionGate:
        gate = cls()
        if isinstance(data, Mapping):
            gate._edit_calls = max(0, int(data.get("edit_calls") or 0))
            gate._test_calls = max(0, int(data.get("test_calls") or 0))
            gate._triggered = bool(data.get("triggered", False))
        return gate


# --- H08-S08-03: Post-review diff relevance check -------------------------------------------------------

_DOC_EXTENSIONS: frozenset[str] = frozenset({".md", ".rst", ".txt", ".adoc"})
_DOC_PREFIXES: tuple[str, ...] = ("docs/", "doc/", ".github/issue_template/")
_DOC_BASENAMES: frozenset[str] = frozenset({
    "readme", "readme.md", "changelog", "changelog.md", "license", "license.md", "notice", "notice.md",
})


def _norm_rel_path(raw: str) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.strip("/")


def _is_doc_path(norm_path: str) -> bool:
    lower = norm_path.casefold()
    base = lower.rsplit("/", 1)[-1]
    if base in _DOC_BASENAMES:
        return True
    if any(lower.startswith(prefix) for prefix in _DOC_PREFIXES):
        return True
    return any(lower.endswith(ext) for ext in _DOC_EXTENSIONS)


def _path_matches_scope(norm_path: str, scope_entries: Iterable[str]) -> bool:
    for entry in scope_entries:
        if not entry:
            continue
        if norm_path == entry or norm_path.startswith(entry + "/"):
            return True
    return False


@dataclass(frozen=True)
class ReviewImpact:
    """H08-S08-03: Outcome of evaluating post-review edits against task/test files."""

    reopen_required: bool
    affected_files: tuple[str, ...]
    unrelated_files: tuple[str, ...]
    reopened_criteria: tuple[str, ...] = ()
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "reopen_required": self.reopen_required,
            "affected_files": list(self.affected_files),
            "unrelated_files": list(self.unrelated_files),
            "reopened_criteria": list(self.reopened_criteria),
            "reason": self.reason,
        }


def evaluate_review_impact(
    changed_files: Iterable[str],
    *,
    task_files: Iterable[str] = (),
    test_files: Iterable[str] = (),
    board: AcceptanceBoard | None = None,
    criterion_files: Mapping[str, Iterable[str]] | None = None,
) -> ReviewImpact:
    """H08-S08-03: Compare post-review edits against task/test files.

    Reopens affected criteria for re-verification while preserving reviewer approval ONLY
    for clearly unrelated edits (e.g. docs or paths outside task/test scope).
    """
    changed = tuple(dict.fromkeys(_norm_rel_path(p) for p in changed_files if _norm_rel_path(p)))
    task_norm = tuple(dict.fromkeys(_norm_rel_path(p) for p in task_files if _norm_rel_path(p)))
    test_norm = tuple(dict.fromkeys(_norm_rel_path(p) for p in test_files if _norm_rel_path(p)))
    scope_all = (*task_norm, *test_norm)

    affected: list[str] = []
    unrelated: list[str] = []
    for path in changed:
        if scope_all:
            if _path_matches_scope(path, scope_all):
                affected.append(path)
            else:
                unrelated.append(path)
        else:
            # Fail-closed when no explicit task/test scope is given: only pure doc edits are unrelated.
            if _is_doc_path(path):
                unrelated.append(path)
            else:
                affected.append(path)

    if not affected:
        return ReviewImpact(
            reopen_required=False,
            affected_files=(),
            unrelated_files=tuple(unrelated),
            reopened_criteria=(),
            reason="unrelated_edits_only" if unrelated else "no_changes",
        )

    reopened: list[str] = []
    if board is not None:
        board._revision += 1
        if criterion_files is not None:
            affected_set = set(affected)
            for criterion in list(board._criteria.values()):
                if criterion.kind == "manual":
                    continue
                mapped = criterion_files.get(criterion.id)
                if mapped is None:
                    # Unmapped non-manual criterion: fail-closed reopen.
                    should_reopen = True
                else:
                    norm_mapped = tuple(_norm_rel_path(p) for p in mapped if _norm_rel_path(p))
                    should_reopen = any(
                        _path_matches_scope(ch, norm_mapped) for ch in affected_set
                    )
                if should_reopen:
                    if criterion.status != "open" or criterion.revision != board._revision:
                        reopened.append(criterion.id)
                    board._store(replace(criterion, status="open", revision=board._revision))
            board._emit(
                "acceptance.revision",
                reason="post_review_diff",
                revision=board._revision,
                reopened=tuple(reopened),
                affected_files=tuple(affected),
            )
        else:
            reopened = list(board._reopen_non_manual("post_review_diff"))

    return ReviewImpact(
        reopen_required=True,
        affected_files=tuple(affected),
        unrelated_files=tuple(unrelated),
        reopened_criteria=tuple(reopened),
        reason="task_or_test_files_modified",
    )


review_impact = evaluate_review_impact


# --- H08-S10-14: EvidenceSpan, StagnationDetector4, Watchdog, IdempotentRetryOnce -----------------------

_SPAN_SPEC_RE = re.compile(r"^(?P<path>.+?):(?P<start>\d+)(?:-(?P<end>\d+))?$")


@dataclass(frozen=True)
class EvidenceSpanResult:
    """Result of model-free structural quote verification for an `EvidenceSpan`."""

    ok: bool
    span: EvidenceSpan
    matched_start: int | None = None
    matched_end: int | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "span": self.span.to_dict(),
            "matched_start": self.matched_start,
            "matched_end": self.matched_end,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class EvidenceSpan:
    """H08-S10-14: Model-free structural quote reference (`path:start-end` + `quote`)."""

    path: str
    start_line: int
    end_line: int
    quote: str

    def __post_init__(self) -> None:
        if not isinstance(self.path, str) or not self.path.strip():
            raise AcceptanceError("invalid_evidence_span", "path должен быть непустой строкой")
        if (
            isinstance(self.start_line, bool)
            or not isinstance(self.start_line, int)
            or self.start_line < 1
        ):
            raise AcceptanceError("invalid_evidence_span", "start_line должен быть целым >= 1")
        if (
            isinstance(self.end_line, bool)
            or not isinstance(self.end_line, int)
            or self.end_line < self.start_line
        ):
            raise AcceptanceError("invalid_evidence_span", "end_line должен быть >= start_line")
        if not isinstance(self.quote, str):
            raise AcceptanceError("invalid_evidence_span", "quote должен быть строкой")
        object.__setattr__(self, "path", self.path.strip())

    @classmethod
    def parse(cls, spec: str, quote: str) -> EvidenceSpan:
        """Parse `'path/to/file.py:10-15'` or `'path/to/file.py:10'` into an `EvidenceSpan`."""
        match = _SPAN_SPEC_RE.fullmatch(str(spec or "").strip())
        if match is None:
            raise AcceptanceError("invalid_evidence_span", f"неверный формат span: {spec!r}")
        start = int(match.group("start"))
        end = int(match.group("end")) if match.group("end") is not None else start
        return cls(path=match.group("path"), start_line=start, end_line=end, quote=quote)

    def verify(self, workspace: Path | str, *, tolerance: int = 3) -> EvidenceSpanResult:
        """Verify `quote` against actual file lines within a `±tolerance` line window (default ±3)."""
        if isinstance(tolerance, bool) or not isinstance(tolerance, int) or tolerance < 0:
            raise AcceptanceError("invalid_evidence_span", "tolerance должен быть целым >= 0")
        quote_norm = self.quote.replace("\r\n", "\n").strip("\n")
        if not quote_norm.strip():
            return EvidenceSpanResult(False, self, reason="empty_quote")

        resolved, err = _resolve_workspace_file(workspace, self.path)
        if resolved is None:
            return EvidenceSpanResult(False, self, reason=err)
        try:
            content = resolved.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return EvidenceSpanResult(False, self, reason="file_unreadable")

        lines = content.splitlines()
        if not lines:
            return EvidenceSpanResult(False, self, reason="file_empty")

        win_start = max(1, self.start_line - tolerance)
        win_end = min(len(lines), self.end_line + tolerance)
        if win_start > win_end:
            return EvidenceSpanResult(False, self, reason="line_range_out_of_bounds")

        quote_lines = quote_norm.split("\n")
        q_len = len(quote_lines)

        # Single-line quote: allow exact substring match on any line in the tolerance window.
        if q_len == 1:
            needle = quote_lines[0].rstrip()
            for line_no in range(win_start, win_end + 1):
                if needle in lines[line_no - 1].rstrip():
                    return EvidenceSpanResult(True, self, matched_start=line_no, matched_end=line_no)
            return EvidenceSpanResult(False, self, reason="quote_not_found_in_window")

        # Multi-line quote: match contiguous lines (comparing rstripped lines) within the window.
        norm_q = [ln.rstrip() for ln in quote_lines]
        for start_idx in range(win_start - 1, win_end - q_len + 1):
            window_slice = [lines[start_idx + offset].rstrip() for offset in range(q_len)]
            if window_slice == norm_q:
                return EvidenceSpanResult(
                    True,
                    self,
                    matched_start=start_idx + 1,
                    matched_end=start_idx + q_len,
                )
        return EvidenceSpanResult(False, self, reason="quote_not_found_in_window")

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "quote": self.quote,
        }


STAGNATION_PATTERNS: tuple[str, ...] = (
    "identical_defect_fingerprint",
    "oscillating_reopen_close",
    "zero_progress_cycles",
    "repeated_identical_check_failure",
)


@dataclass(frozen=True)
class StagnationReport:
    """Result of evaluating 4-pattern stagnation detection on a cycle."""

    stagnated: bool
    patterns: tuple[str, ...]
    cycle: int
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "stagnated": self.stagnated,
            "patterns": list(self.patterns),
            "cycle": self.cycle,
            "detail": self.detail,
        }


class StagnationDetector4:
    """H08-S10-14: 4-pattern stagnation detector.

    Detects:
    1. `identical_defect_fingerprint` — consecutive identical non-empty defect fingerprints;
    2. `oscillating_reopen_close` — criterion status or defect fingerprint oscillating (A→B→A→B or open→met→open→met);
    3. `zero_progress_cycles` — consecutive cycles with open defects and non-increasing met count;
    4. `repeated_identical_check_failure` — same `(check_id, failure_fingerprint)` failing consecutively.
    """

    def __init__(
        self,
        *,
        fingerprint_threshold: int = 2,
        zero_progress_threshold: int = 3,
        check_failure_threshold: int = 2,
    ) -> None:
        self._fingerprint_threshold = max(2, int(fingerprint_threshold))
        self._zero_progress_threshold = max(2, int(zero_progress_threshold))
        self._check_failure_threshold = max(2, int(check_failure_threshold))
        self._cycle: int = 0
        self._fingerprints: list[str] = []
        self.fingerprint_streak = 0
        self._met_history: list[int] = []
        self._zero_progress_streak: int = 0
        self._status_history: dict[str, list[str]] = {}
        self._check_failure_streaks: dict[tuple[str, str], int] = {}

    @property
    def cycle(self) -> int:
        return self._cycle

    def restore_fingerprint(self, fingerprint: str, streak: int) -> None:
        self._fingerprints = [fingerprint] * min(streak, max(4, self._fingerprint_threshold))
        self.fingerprint_streak = streak

    def record_cycle(
        self,
        *,
        defect_fingerprint: str = "",
        open_count: int = 0,
        met_count: int = 0,
        criterion_statuses: Mapping[str, str] | None = None,
        failed_checks: Mapping[str, str] | None = None,
    ) -> StagnationReport:
        """Record one execution/review cycle and detect any of the 4 stagnation patterns."""
        self._cycle += 1
        fp = str(defect_fingerprint or "").strip()
        self.fingerprint_streak = (self.fingerprint_streak + 1
                                   if fp and self._fingerprints and self._fingerprints[-1] == fp
                                   else int(bool(fp)))
        self._fingerprints.append(fp)

        patterns: list[str] = []
        details: list[str] = []

        # Pattern 1: identical defect fingerprint
        if fp and len(self._fingerprints) >= self._fingerprint_threshold:
            tail = self._fingerprints[-self._fingerprint_threshold :]
            if all(item == fp for item in tail):
                patterns.append("identical_defect_fingerprint")
                details.append(f"fingerprint repeated {self._fingerprint_threshold}x")

        # Pattern 2: oscillating reopen/close (criterion status or fingerprint A->B->A->B)
        oscillating = False
        if criterion_statuses:
            for cid, status in criterion_statuses.items():
                hist = self._status_history.setdefault(str(cid), [])
                norm_st = str(status)
                if not hist or hist[-1] != norm_st:
                    hist.append(norm_st)
                if len(hist) >= 4:
                    a, b, c, d = hist[-4:]
                    if a == c and b == d and a != b:
                        oscillating = True
        if not oscillating and len(self._fingerprints) >= 4:
            a, b, c, d = self._fingerprints[-4:]
            if a and b and a == c and b == d and a != b:
                oscillating = True
        if oscillating:
            patterns.append("oscillating_reopen_close")
            details.append("oscillating reopen/close detected")

        # Pattern 3: zero-progress cycles
        prev_met = self._met_history[-1] if self._met_history else None
        self._met_history.append(int(met_count))
        if int(open_count) > 0 and prev_met is not None and int(met_count) <= prev_met:
            self._zero_progress_streak += 1
        else:
            self._zero_progress_streak = 0
        if self._zero_progress_streak >= self._zero_progress_threshold:
            patterns.append("zero_progress_cycles")
            details.append(f"zero progress for {self._zero_progress_streak} cycles")

        # Pattern 4: repeated identical check failure
        current_failures: set[tuple[str, str]] = set()
        if failed_checks:
            for check_id, fail_fp in failed_checks.items():
                key = (str(check_id), str(fail_fp))
                current_failures.add(key)
                self._check_failure_streaks[key] = self._check_failure_streaks.get(key, 0) + 1
        for key in list(self._check_failure_streaks):
            if key not in current_failures:
                del self._check_failure_streaks[key]
        repeated_checks = [
            key[0]
            for key, count in self._check_failure_streaks.items()
            if count >= self._check_failure_threshold
        ]
        if repeated_checks:
            patterns.append("repeated_identical_check_failure")
            details.append(f"repeated check failure: {', '.join(sorted(repeated_checks))}")

        return StagnationReport(
            stagnated=bool(patterns),
            patterns=tuple(patterns),
            cycle=self._cycle,
            detail="; ".join(details),
        )

    def record_board(
        self,
        board: AcceptanceBoard,
        *,
        failed_checks: Mapping[str, str] | None = None,
    ) -> StagnationReport:
        """Convenience wrapper that extracts defect fingerprint and statuses from an `AcceptanceBoard`."""
        rep = board.report()
        statuses = {criterion.id: criterion.status for criterion in board.criteria}
        return self.record_cycle(
            defect_fingerprint=board.review_fingerprint(),
            open_count=rep["open"] + rep["blocked"],
            met_count=rep["met"],
            criterion_statuses=statuses,
            failed_checks=failed_checks,
        )


class Watchdog:
    """H08-S10-14: A20 wall-clock time-budget watchdog anchored to original `created_at`.

    The anchor timestamp NEVER resets on pause/resume or checkpoint restore.
    """

    def __init__(
        self,
        budget_seconds: float,
        *,
        created_at: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if (
            isinstance(budget_seconds, bool)
            or not isinstance(budget_seconds, (int, float))
            or not math.isfinite(budget_seconds)
            or budget_seconds <= 0
        ):
            raise AcceptanceError("invalid_watchdog_budget", "budget_seconds должен быть > 0")
        self._clock: Callable[[], float] = clock or time.time
        self._budget_seconds: float = float(budget_seconds)
        if created_at is not None:
            if (
                isinstance(created_at, bool)
                or not isinstance(created_at, (int, float))
                or not math.isfinite(created_at)
            ):
                raise AcceptanceError("invalid_watchdog_anchor", "created_at должен быть конечным числом")
            self._created_at: float = float(created_at)
        else:
            self._created_at = float(self._clock())
        self._paused: bool = False
        self._pause_count: int = 0

    @property
    def created_at(self) -> float:
        return self._created_at

    @property
    def budget_seconds(self) -> float:
        return self._budget_seconds

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def pause_count(self) -> int:
        return self._pause_count

    def pause(self) -> None:
        """Mark paused; anchor `created_at` is NEVER modified."""
        if not self._paused:
            self._paused = True
            self._pause_count += 1

    def resume(self) -> None:
        """Mark resumed; anchor `created_at` is NEVER reset."""
        self._paused = False

    def elapsed_seconds(self) -> float:
        return max(0.0, float(self._clock()) - self._created_at)

    def remaining_seconds(self) -> float:
        return max(0.0, self._budget_seconds - self.elapsed_seconds())

    @property
    def expired(self) -> bool:
        return self.elapsed_seconds() >= self._budget_seconds

    def check(self) -> None:
        if self.expired:
            raise AcceptanceError(
                "watchdog_expired",
                f"A20 wall-clock бюджет истёк ({self.elapsed_seconds():.1f}s >= {self._budget_seconds:.1f}s)",
                budget_seconds=self._budget_seconds,
                created_at=self._created_at,
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "created_at": self._created_at,
            "budget_seconds": self._budget_seconds,
            "paused": self._paused,
            "pause_count": self._pause_count,
        }

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        clock: Callable[[], float] | None = None,
    ) -> Watchdog:
        if not isinstance(data, Mapping):
            raise AcceptanceError("invalid_watchdog_state", "состояние Watchdog должно быть объектом")
        wd = cls(
            budget_seconds=float(data["budget_seconds"]),
            created_at=float(data["created_at"]),
            clock=clock,
        )
        wd._paused = bool(data.get("paused", False))
        wd._pause_count = max(0, int(data.get("pause_count", 0) or 0))
        return wd


RETRYABLE_UNKNOWN_OUTCOMES: frozenset[str] = frozenset({"unknown_timeout", "unknown_no_handle"})


@dataclass(frozen=True)
class RetryDecision:
    """Decision from `IdempotentRetryOnce` for an idempotency key."""

    allowed: bool
    idempotency_key: str
    attempt: int
    outcome: str
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "idempotency_key": self.idempotency_key,
            "attempt": self.attempt,
            "outcome": self.outcome,
            "reason": self.reason,
        }


class IdempotentRetryOnce:
    """H08-S10-14 / B30: Exactly-1 retry helper for `unknown_timeout` / `unknown_no_handle`."""

    def __init__(self) -> None:
        self._retries: dict[str, int] = {}

    def retries_used(self, idempotency_key: str) -> int:
        return self._retries.get(str(idempotency_key), 0)

    def request_retry(self, idempotency_key: str, outcome: str) -> RetryDecision:
        """Grant at most 1 retry per `idempotency_key` for `unknown_timeout` / `unknown_no_handle`."""
        key = str(idempotency_key or "").strip()
        if not key:
            raise AcceptanceError("invalid_idempotency_key", "idempotency_key должен быть непустым")
        norm_outcome = str(outcome or "").strip()
        used = self._retries.get(key, 0)
        if norm_outcome not in RETRYABLE_UNKNOWN_OUTCOMES:
            return RetryDecision(
                allowed=False,
                idempotency_key=key,
                attempt=used,
                outcome=norm_outcome,
                reason="outcome_not_retryable",
            )
        if used >= 1:
            return RetryDecision(
                allowed=False,
                idempotency_key=key,
                attempt=used + 1,
                outcome=norm_outcome,
                reason="retry_limit_exceeded",
            )
        self._retries[key] = 1
        return RetryDecision(
            allowed=True,
            idempotency_key=key,
            attempt=1,
            outcome=norm_outcome,
            reason="retry_once_granted",
        )

    def execute(
        self,
        idempotency_key: str,
        fn: Callable[[], _T],
        *,
        classify_error: Callable[[BaseException], str | None] | None = None,
    ) -> _T:
        """Execute `fn` and retry at most once on `unknown_timeout` / `unknown_no_handle`."""
        while True:
            try:
                return fn()
            except Exception as exc:  # noqa: BLE001
                outcome = (
                    classify_error(exc)
                    if classify_error is not None
                    else getattr(exc, "code", None)
                )
                decision = self.request_retry(idempotency_key, str(outcome or ""))
                if not decision.allowed:
                    raise

    def to_dict(self) -> dict[str, Any]:
        return {"retries": dict(self._retries)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> IdempotentRetryOnce:
        helper = cls()
        if isinstance(data, Mapping) and isinstance(data.get("retries"), Mapping):
            for key, count in data["retries"].items():
                if isinstance(key, str) and key.strip() and isinstance(count, int) and not isinstance(count, bool):
                    helper._retries[key.strip()] = max(0, count)
        return helper
