"""Goal mode (`S137-01`, `S137-02`, `S137-03`).

The goal is an objective plus machine-checkable checks.  An *independent*
verifier reads the run's tool evidence (never the model's own wording) and
accepts `finish` only when every check has a fresh quote from a tool result.
No evidence means "not yet": the cycle continues.  Limits stay the harness
ones — wall-clock seconds and steps/cycles, never tokens (A20).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .safety import redact

GOAL_CHECK_KINDS = frozenset({"contains", "regex", "absent", "exit"})
MAX_GOAL_CHECKS = 20
MAX_GOAL_EVIDENCE = 4000
MAX_GOAL_QUOTE = 300

PAUSE_INTERRUPTED = "interrupted"
PAUSE_VERIFIER_FAILED = "verifier_failed"
PAUSE_NO_PROGRESS = "no_progress"
PAUSE_LIMIT = "limit"
PAUSE_REASONS = frozenset({PAUSE_INTERRUPTED, PAUSE_VERIFIER_FAILED, PAUSE_NO_PROGRESS, PAUSE_LIMIT})

# Reasons that mean "the run hit a time/step/cycle ceiling" — `limit` (S137-03).
_LIMIT_REASONS = frozenset({
    "steps", "seconds_exhausted", "minutes", "deadline", "budget_exceeded",
    "cycles_exhausted", "usd", "hard_usd", "tokens_exhausted",
})
_INTERRUPT_REASONS = frozenset({
    "stopped", "user", "shutdown", "interrupt", "disconnect", "window_close",
    "model_error", "protocol_errors", "crash", "child_crash",
})
FINISH_REASONS = frozenset({"finish", "stopped"})

GOAL_MODE_PROMPT = (
    "РЕЖИМ ЦЕЛИ: владелец задал objective и машинные проверки. Независимый verifier принимает finish "
    "только при свежей цитате вывода инструмента или exit code по каждой проверке; без доказательства "
    "ответ «not yet», и цикл продолжается. Не подменяй доказательство словами: выполни проверяющее "
    "действие (read/grep/поиск/web) и заверши finish после этого. Бюджет — только время и шаги."
)


class GoalError(ValueError):
    """Invalid goal spec or check."""


@dataclass(frozen=True)
class GoalCheck:
    kind: str
    value: str
    raw: str

    @property
    def label(self) -> str:
        return self.raw


def parse_check(text: str) -> GoalCheck:
    """Parse one check: `contains:<text>`, `regex:<pattern>`, `absent:<text>`, `exit:<code>`."""
    if not isinstance(text, str) or not text.strip():
        raise GoalError("пустая проверка цели")
    raw = text.strip()
    kind, sep, value = raw.partition(":")
    kind = kind.strip().lower()
    if not sep or kind not in GOAL_CHECK_KINDS or not value.strip():
        raise GoalError(f"проверка {raw!r}: ожидается contains:/regex:/absent:/exit:")
    value = value.strip()
    if kind == "exit":
        if not re.fullmatch(r"-?\d{1,3}", value):
            raise GoalError(f"проверка {raw!r}: exit требует целый код")
    if kind == "regex":
        try:
            re.compile(value)
        except re.error as exc:
            raise GoalError(f"проверка {raw!r}: некорректное regex ({exc})") from None
    return GoalCheck(kind=kind, value=value, raw=raw)


def parse_checks(values: Any) -> tuple[GoalCheck, ...]:
    if values is None:
        return ()
    if isinstance(values, str):
        values = [part for part in values.split(";") if part.strip()]
    if not isinstance(values, (list, tuple)):
        raise GoalError("checks должны быть списком строк")
    checks = tuple(parse_check(str(value)) for value in values)
    if len(checks) > MAX_GOAL_CHECKS:
        raise GoalError(f"не больше {MAX_GOAL_CHECKS} проверок цели")
    return checks


@dataclass(frozen=True)
class GoalSpec:
    objective: str
    checks: tuple[GoalCheck, ...] = ()
    source: str = "owner"

    def to_dict(self) -> dict[str, Any]:
        return {"objective": self.objective, "checks": [check.raw for check in self.checks],
                "source": self.source}

    @classmethod
    def from_dict(cls, raw: Any) -> "GoalSpec | None":
        if not isinstance(raw, dict):
            return None
        objective = raw.get("objective")
        if not isinstance(objective, str) or not objective.strip():
            return None
        try:
            checks = parse_checks(raw.get("checks"))
        except GoalError:
            return None
        return cls(objective=objective.strip(), checks=checks, source=str(raw.get("source") or "owner"))


@dataclass(frozen=True)
class GoalCheckResult:
    check: str
    status: str  # passed | failed | no_evidence
    evidence: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"check": self.check, "status": self.status,
                **({"evidence": self.evidence} if self.evidence else {})}


@dataclass(frozen=True)
class GoalVerification:
    passed: bool
    results: tuple[GoalCheckResult, ...]
    evidence_count: int
    newest_step: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "checks": [result.to_dict() for result in self.results],
            "evidence_count": self.evidence_count,
            "newest_step": self.newest_step,
        }

    def not_yet_text(self) -> str:
        missing = [result for result in self.results if result.status != "passed"]
        if not self.results:
            return "Цель ещё не подтверждена: нет проверок и свежего доказательства инструментов."
        details = []
        for result in missing[:MAX_GOAL_CHECKS]:
            hint = "нет доказательства" if result.status == "no_evidence" else "не выполнено"
            details.append(f"- {result.check}: {hint}")
        return ("Цель ещё НЕ подтверждена (not yet): " + "; ".join(details)
                + ". Выполни проверяющее действие инструментом (read/grep/поиск/web) и вызови finish "
                  "только при свежей цитате вывода или exit code.")


def _quote(text: str, match_start: int, match_end: int) -> str:
    start = max(0, text.rfind("\n", 0, match_start) + 1)
    end = text.find("\n", match_end)
    line = text[start:end if end >= 0 else len(text)].strip()
    return redact(line)[:MAX_GOAL_QUOTE]


_EXIT_RE = re.compile(r"(?:exit(?:\s*code)?|код\s+возврата)\D{0,6}(-?\d+)", re.IGNORECASE)


def verify_goal(spec: GoalSpec, evidence: list[dict[str, Any]]) -> GoalVerification:
    """Check every goal check against fresh tool evidence (quotes or exit codes)."""
    usable = [item for item in evidence
              if isinstance(item.get("text"), str) and item["text"].strip()]
    newest = max((int(item.get("step") or 0) for item in evidence), default=0)
    results: list[GoalCheckResult] = []
    for check in spec.checks:
        found: tuple[str, int, int] | None = None
        for item in usable:
            text = str(item["text"])[:MAX_GOAL_EVIDENCE]
            if check.kind in ("contains", "absent"):
                idx = text.casefold().find(check.value.casefold())
                if check.kind == "contains" and idx >= 0:
                    found = (text, idx, idx + len(check.value))
                    break
                if check.kind == "absent" and idx >= 0:
                    found = (text, idx, idx + len(check.value))
                    break
            elif check.kind == "regex":
                match = re.search(check.value, text)
                if match is not None:
                    found = (text, match.start(), max(match.end(), match.start() + 1))
                    break
            else:  # exit
                match = _EXIT_RE.search(text)
                if match is not None and int(match.group(1)) == int(check.value):
                    found = (text, match.start(1), match.end(1))
                    break
        if check.kind == "absent":
            if not usable:
                results.append(GoalCheckResult(check.raw, "no_evidence"))
            elif found is None:
                # Absence is proven by the newest fresh observation, quoted as-is.
                item = usable[-1]
                quote = redact(str(item["text"]))[:MAX_GOAL_QUOTE]
                results.append(GoalCheckResult(check.raw, "passed", quote))
            else:
                results.append(GoalCheckResult(check.raw, "failed", _quote(*found)))
        elif found is not None:
            results.append(GoalCheckResult(check.raw, "passed", _quote(*found)))
        elif not usable:
            results.append(GoalCheckResult(check.raw, "no_evidence"))
        else:
            results.append(GoalCheckResult(check.raw, "failed"))
    passed = bool(spec.checks) and all(result.status == "passed" for result in results)
    return GoalVerification(passed=passed, results=tuple(results), evidence_count=len(usable), newest_step=newest)


class GoalRuntime:
    """No-progress accounting for goal verification attempts (3 in a row)."""

    def __init__(self, no_progress_limit: int = 3) -> None:
        self.no_progress_limit = max(1, int(no_progress_limit))
        self._streak = 0
        self._passed: set[str] = set()
        # 0 evidence is not "new evidence": three finish attempts with no tool
        # proof must end in no_progress, not reset the streak every time.
        self._evidence_seen = 0

    @property
    def streak(self) -> int:
        return self._streak

    @property
    def passed_checks(self) -> frozenset[str]:
        return frozenset(self._passed)

    def note(self, verification: GoalVerification) -> int:
        passed_now = {result.check for result in verification.results if result.status == "passed"}
        new_pass = bool(passed_now - self._passed)
        new_evidence = verification.evidence_count > self._evidence_seen
        if new_pass or new_evidence:
            self._streak = 0
        else:
            self._streak += 1
        self._passed |= passed_now
        self._evidence_seen = max(self._evidence_seen, verification.evidence_count)
        return self._streak

    def should_pause(self) -> bool:
        return self._streak >= self.no_progress_limit


def pause_reason_for(stop_reason: str, partial: bool) -> str | None:
    """S137-03: every pause/stop carries one of the four reasons."""
    if stop_reason == "finish" and not partial:
        return None
    if stop_reason in ("waiting_plan", "waiting_children", "input_required",
                       "permission_required", "secret_required"):
        # These pauses are named by their own stop_reason, not by a goal failure.
        return None
    if stop_reason == "no_progress":
        return PAUSE_NO_PROGRESS
    if stop_reason == "verification_failed":
        return PAUSE_VERIFIER_FAILED
    if stop_reason in _LIMIT_REASONS:
        return PAUSE_LIMIT
    if stop_reason in _INTERRUPT_REASONS:
        return PAUSE_INTERRUPTED
    return PAUSE_INTERRUPTED if partial else None
