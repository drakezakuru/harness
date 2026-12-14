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

import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from .safety import redact

KINDS: frozenset[str] = frozenset({"tool_result", "check", "manual"})
STATUSES: frozenset[str] = frozenset({"open", "met", "blocked"})
EVIDENCE_CHARS = 240
EventSink = Callable[[str, Mapping[str, Any]], None]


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
class Evidence:
    """Одно доказательство: ревизия, источник, шаг/действие и короткая сводка."""

    revision: int
    kind: str
    summary: str = ""
    ok: bool = False
    step: int | None = None
    action: str | None = None
    check_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "kind": self.kind,
            "summary": self.summary,
            "ok": self.ok,
            "step": self.step,
            "action": self.action,
            "check_id": self.check_id,
        }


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
        return {
            "id": self.id,
            "text": self.text,
            "kind": self.kind,
            "required": self.required,
            "revision": self.revision,
            "status": self.status,
            "evidence": [item.to_dict() for item in self.evidence],
        }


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
        self._criteria: dict[str, Criterion] = {criterion.id: criterion for criterion in items}
        floor = max((criterion.revision for criterion in items), default=0)
        self._revision = max(int(revision or 0), floor)
        self._emit_sink = emit
        self._events: list[tuple[str, dict[str, Any]]] = []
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
    ) -> bool:
        """Успешный tool-вызов в текущей ревизии закрывает ``tool_result``; иначе — нет."""
        self._require(criterion_id, "tool_result")
        current = self._current(revision)
        attempt_revision = self._revision if revision is None else int(revision)
        self._append_evidence(
            criterion_id,
            Evidence(
                revision=attempt_revision,
                kind="tool_result",
                summary=_short_evidence(evidence),
                ok=bool(ok) and current,
                step=step,
                action=action,
            ),
        )
        if not ok or not current:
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
    ) -> bool:
        """Успешная проверка с тем же ``check_id`` в текущей ревизии закрывает ``check``."""
        criterion = self._require(criterion_id, "check")
        expected = _check_id(criterion.text)
        current = self._current(revision)
        matched = check_id is None or expected is None or str(check_id) == expected
        attempt_revision = self._revision if revision is None else int(revision)
        self._append_evidence(
            criterion_id,
            Evidence(
                revision=attempt_revision,
                kind="check",
                summary=_short_evidence(evidence)
                or (f"{check_id or expected or 'check'}: {'pass' if passed else 'fail'}"),
                ok=bool(passed) and current and matched,
                step=step,
                check_id=str(check_id) if check_id is not None else expected,
            ),
        )
        if not passed or not current or not matched:
            return False
        if criterion.revision != self._revision:
            return False
        self._close(criterion_id)
        return True

    def confirm_manual(
        self, criterion_id: str, *, evidence: str, step: int | None = None
    ) -> bool:
        """Явное подтверждение владельца; текст модели этот путь не вызывает."""
        criterion = self._require(criterion_id, "manual")
        self._append_evidence(
            criterion_id,
            Evidence(
                revision=self._revision,
                kind="manual",
                summary=_short_evidence(evidence),
                ok=True,
                step=step,
            ),
        )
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
        return True

    # --- finish и отчёт ---------------------------------------------------------------------------------
    def finish_gate(self) -> FinishGate:
        """Разрешить finish только без обязательных open/blocked критериев."""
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
        return {
            "schema": 1,
            "revision": self._revision,
            "criteria": [criterion.to_dict() for criterion in self._criteria.values()],
        }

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
                )
                for item in raw.get("evidence", ())
                if isinstance(item, Mapping)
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
                )
            )
        revision = data.get("revision")
        return cls(
            criteria,
            revision=int(revision) if isinstance(revision, int) and not isinstance(revision, bool) else None,
            emit=emit,
        )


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
