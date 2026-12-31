"""Goal mode (`S137-01`, `S137-02`, `S137-03`).

The goal is an objective plus machine-checkable checks.  An *independent*
verifier reads the run's tool evidence (never the model's own wording) and
accepts `finish` only when every check has a fresh quote from a tool result.
No evidence means "not yet": the cycle continues.  Limits stay the harness
ones — wall-clock seconds and steps/cycles, never tokens (A20).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .safety import redact
from .secret_paths import is_secret_read_denied, is_vcs_or_config_path

GOAL_CHECK_KINDS = frozenset({"contains", "regex", "absent", "exit", "file"})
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
    """Parse a tool-result check or `file:<workspace path>:<expected SHA-256>`."""
    if not isinstance(text, str) or not text.strip():
        raise GoalError("пустая проверка цели")
    raw = text.strip()
    kind, sep, value = raw.partition(":")
    kind = kind.strip().lower()
    if not sep or kind not in GOAL_CHECK_KINDS or not value.strip():
        raise GoalError(f"проверка {raw!r}: ожидается contains:/regex:/absent:/exit:/file:")
    value = value.strip()
    if kind == "file":
        path, _, expected = value.rpartition(":")
        if (not re.fullmatch(r"[0-9a-fA-F]{64}", expected) or any(c in path for c in "\\:")
                or not path.isprintable() or any(p in ("", ".", "..") for p in path.split("/"))
                or is_secret_read_denied(path) or is_vcs_or_config_path(path)):
            raise GoalError("file: нужен разрешённый относительный путь и SHA-256 результата")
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


def verify_goal(spec: GoalSpec, evidence: list[dict[str, Any]], *,
                file_digest: Callable[[str], str | None] | None = None) -> GoalVerification:
    """Check tool evidence; a file additionally needs a matching digest at finish."""
    usable = [item for item in evidence
              if isinstance(item.get("text"), str) and item["text"].strip()]
    newest = max((int(item.get("step") or 0) for item in evidence), default=0)
    results: list[GoalCheckResult] = []
    for check in spec.checks:
        if check.kind == "file":
            path, _, expected = check.value.rpartition(":")
            read = next((item for item in reversed(usable) if item.get("read_path") == path), None)
            if read is None or file_digest is None:
                results.append(GoalCheckResult(check.raw, "no_evidence"))
            elif read.get("read_digest") == expected.lower() == file_digest(path):
                results.append(GoalCheckResult(check.raw, "passed", "read + SHA-256"))
            else:
                results.append(GoalCheckResult(check.raw, "failed"))
            continue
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


# --- H08-S06-10: no_progress_circuit_breaker (A20: steps/seconds only, no token budgets) ----------------
@dataclass(frozen=True)
class CircuitBreakerDecision:
    tripped: bool
    streak: int
    empty_streak: int
    backoff_seconds: float
    backoff_steps: int
    reason: str = ""
    detail: str = ""


class NoProgressCircuitBreaker:
    """Autonomous goal circuit breaker (`H08-S06-10`).

    Tracks consecutive turns without an actual `committed_file_change` (ignoring
    empty no-op edits) and consecutive empty model responses. Applies increasing
    backoff in seconds/steps (A20, never token budgets) and cleanly trips to stop
    the cycle instead of burning steps idly.
    """

    def __init__(
        self,
        *,
        max_no_progress_turns: int = 5,
        max_empty_responses: int = 3,
        base_backoff_s: float = 0.5,
        max_backoff_s: float = 16.0,
        backoff_factor: float = 2.0,
        base_backoff_steps: int = 1,
    ) -> None:
        self.max_no_progress_turns = max(1, int(max_no_progress_turns))
        self.max_empty_responses = max(1, int(max_empty_responses))
        self.base_backoff_s = max(0.0, float(base_backoff_s))
        self.max_backoff_s = max(self.base_backoff_s, float(max_backoff_s))
        self.backoff_factor = max(1.0, float(backoff_factor))
        self.base_backoff_steps = max(1, int(base_backoff_steps))

        self._no_progress_streak = 0
        self._empty_streak = 0
        self._tripped = False
        self._total_backoff_s = 0.0
        self._pending_backoff_s = 0.0
        self._last_decision: CircuitBreakerDecision | None = None

    @property
    def tripped(self) -> bool:
        return self._tripped

    @property
    def streak(self) -> int:
        return self._no_progress_streak

    @property
    def empty_streak(self) -> int:
        return self._empty_streak

    @property
    def total_backoff_s(self) -> float:
        return self._total_backoff_s

    @property
    def last_decision(self) -> CircuitBreakerDecision | None:
        return self._last_decision

    def consume_pending_backoff_s(self) -> float:
        delay, self._pending_backoff_s = self._pending_backoff_s, 0.0
        return delay

    def reset(self) -> None:
        self._no_progress_streak = 0
        self._empty_streak = 0
        self._tripped = False
        self._pending_backoff_s = 0.0
        self._last_decision = None

    def record_turn(
        self,
        *,
        committed_file_change: bool = False,
        noop_edit: bool = False,
        empty_response: bool = False,
    ) -> CircuitBreakerDecision:
        """Record one autonomous goal turn and return backoff / trip decision."""
        effective_change = bool(committed_file_change) and not bool(noop_edit) and not bool(empty_response)
        if effective_change:
            self._no_progress_streak = 0
            self._empty_streak = 0
            self._pending_backoff_s = 0.0
            decision = CircuitBreakerDecision(
                tripped=False,
                streak=0,
                empty_streak=0,
                backoff_seconds=0.0,
                backoff_steps=0,
            )
            self._last_decision = decision
            return decision

        self._no_progress_streak += 1
        if empty_response:
            self._empty_streak += 1
        else:
            self._empty_streak = 0

        backoff_s = min(
            self.max_backoff_s,
            self.base_backoff_s * (self.backoff_factor ** (self._no_progress_streak - 1)),
        )
        backoff_steps = self.base_backoff_steps * self._no_progress_streak
        self._total_backoff_s += backoff_s

        if self._empty_streak >= self.max_empty_responses:
            self._tripped = True
            self._pending_backoff_s = 0.0
            decision = CircuitBreakerDecision(
                tripped=True,
                streak=self._no_progress_streak,
                empty_streak=self._empty_streak,
                backoff_seconds=backoff_s,
                backoff_steps=backoff_steps,
                reason="empty_response_circuit_breaker",
                detail=(
                    f"no_progress_circuit_breaker: {self._empty_streak} empty model responses "
                    f"in a row (backoff={backoff_s:g}s, steps={backoff_steps})"
                ),
            )
        elif self._no_progress_streak >= self.max_no_progress_turns:
            self._tripped = True
            self._pending_backoff_s = 0.0
            decision = CircuitBreakerDecision(
                tripped=True,
                streak=self._no_progress_streak,
                empty_streak=self._empty_streak,
                backoff_seconds=backoff_s,
                backoff_steps=backoff_steps,
                reason="no_progress_circuit_breaker",
                detail=(
                    f"no_progress_circuit_breaker: {self._no_progress_streak} consecutive turns "
                    f"without committed_file_change (backoff={backoff_s:g}s, steps={backoff_steps})"
                ),
            )
        else:
            self._pending_backoff_s = backoff_s
            decision = CircuitBreakerDecision(
                tripped=False,
                streak=self._no_progress_streak,
                empty_streak=self._empty_streak,
                backoff_seconds=backoff_s,
                backoff_steps=backoff_steps,
            )
        self._last_decision = decision
        return decision


def no_progress_circuit_breaker(
    *,
    max_no_progress_turns: int = 5,
    max_empty_responses: int = 3,
    base_backoff_s: float = 0.5,
    max_backoff_s: float = 16.0,
    backoff_factor: float = 2.0,
    base_backoff_steps: int = 1,
) -> NoProgressCircuitBreaker:
    """Create a `NoProgressCircuitBreaker` for the autonomous goal loop (`H08-S06-10`)."""
    return NoProgressCircuitBreaker(
        max_no_progress_turns=max_no_progress_turns,
        max_empty_responses=max_empty_responses,
        base_backoff_s=base_backoff_s,
        max_backoff_s=max_backoff_s,
        backoff_factor=backoff_factor,
        base_backoff_steps=base_backoff_steps,
    )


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
