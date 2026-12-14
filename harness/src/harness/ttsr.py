"""Lightweight TTSR (Time-Traveling Stream Rules) engine (H08-S05-07).

Evaluates deterministic regex and Python AST rules incrementally over streamed
model output. When a rule triggers mid-stream, returns a `TtsrInterrupt`
directive, injects the reminder rule into context, and signals a clean
generation retry bounded by an A20 retry step cap.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

DEFAULT_TTSR_RETRY_CAP = 3  # A20 retry step cap (steps only)

_PYTHON_FENCE_RE = re.compile(
    r"```(?:python|py)?[ \t]*\n(.*?)(?:```|\Z)",
    re.DOTALL | re.IGNORECASE,
)


def _validate_retry_cap(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("TTSR retry_cap must be a positive integer (A20 step cap)")
    return value


def _call_target_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        parts: list[str] = [func.attr]
        cur = func.value
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
            return ".".join(reversed(parts))
        return func.attr
    return None


def _extract_python_candidates(text: str, *, code_fences_only: bool) -> list[str]:
    """Extract parseable Python code candidates from streamed text without crashing on partial chunks."""
    candidates: list[str] = []
    for match in _PYTHON_FENCE_RE.finditer(text):
        snippet = match.group(1)
        if snippet and snippet.strip():
            candidates.append(snippet)
    if not code_fences_only and text.strip():
        candidates.append(text)
    return candidates


def _parse_incremental_python(snippet: str) -> ast.Module | None:
    """Parse complete Python or longest complete line-prefix of a streamed snippet."""
    try:
        return ast.parse(snippet)
    except SyntaxError:
        pass
    lines = snippet.splitlines()
    for end in range(len(lines) - 1, 0, -1):
        prefix = "\n".join(lines[:end])
        if not prefix.strip():
            continue
        try:
            return ast.parse(prefix)
        except SyntaxError:
            continue
    return None


@dataclass
class TtsrRule:
    """Deterministic regex or Python AST rule evaluated incrementally during streaming."""

    rule_id: str
    reminder: str
    pattern: str | None = None
    regex_flags: int = 0
    ast_predicate: Callable[[ast.AST], bool] | None = None
    ast_node_types: tuple[type[ast.AST], ...] = ()
    ast_call_names: tuple[str, ...] = ()
    code_fences_only: bool = False
    enabled: bool = True
    _compiled: re.Pattern[str] | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self.rule_id = str(self.rule_id or "").strip()
        self.reminder = str(self.reminder or "").strip()
        if not self.rule_id:
            raise ValueError("TtsrRule.rule_id must be non-empty")
        if not self.reminder:
            raise ValueError("TtsrRule.reminder must be non-empty")
        has_ast = bool(self.ast_predicate is not None or self.ast_node_types or self.ast_call_names)
        if self.pattern is None and not has_ast:
            raise ValueError("TtsrRule requires at least one regex pattern or Python AST condition")
        if self.pattern is not None:
            self._compiled = re.compile(self.pattern, self.regex_flags)

    @property
    def has_ast_condition(self) -> bool:
        return bool(self.ast_predicate is not None or self.ast_node_types or self.ast_call_names)

    def evaluate(self, text: str) -> tuple[str, str] | None:
        """Return `(condition_kind, matched_excerpt)` if the rule triggers on `text`, else `None`."""
        if not self.enabled or not text:
            return None

        if self._compiled is not None:
            match = self._compiled.search(text)
            if match is not None:
                return "regex", match.group(0)[:200]

        if self.has_ast_condition:
            call_names = set(self.ast_call_names)
            for snippet in _extract_python_candidates(text, code_fences_only=self.code_fences_only):
                tree = _parse_incremental_python(snippet)
                if tree is None:
                    continue
                for node in ast.walk(tree):
                    if self.ast_node_types and isinstance(node, self.ast_node_types):
                        return "ast", type(node).__name__
                    if call_names and isinstance(node, ast.Call):
                        target = _call_target_name(node)
                        if target is not None and (target in call_names or target.split(".")[-1] in call_names):
                            return "ast", f"call:{target}"
                    if self.ast_predicate is not None and bool(self.ast_predicate(node)):
                        return "ast", type(node).__name__
        return None


@dataclass(frozen=True)
class TtsrInterrupt:
    """Mid-stream interrupt directive returned when a TTSR rule triggers."""

    rule_id: str
    reason: str
    reminder: str
    injected_context: str
    retry: bool
    retry_step: int
    retry_cap: int
    matched_excerpt: str = ""
    condition_kind: str = "regex"

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "reason": self.reason,
            "reminder": self.reminder,
            "injected_context": self.injected_context,
            "retry": self.retry,
            "retry_step": self.retry_step,
            "retry_cap": self.retry_cap,
            "matched_excerpt": self.matched_excerpt,
            "condition_kind": self.condition_kind,
        }


def format_ttsr_reminder(rule_id: str, reminder: str) -> str:
    """Format a deterministic reminder block for context injection before generation retry."""
    return f"[TTSR REMINDER:{rule_id}] {reminder}"


class TtsrStreamSession:
    """Stateful incremental stream monitor for a single generation + bounded A20 retries."""

    def __init__(
        self,
        rules: Sequence[TtsrRule],
        *,
        retry_cap: int = DEFAULT_TTSR_RETRY_CAP,
    ) -> None:
        self._rules: tuple[TtsrRule, ...] = tuple(rules)
        self._retry_cap = _validate_retry_cap(retry_cap)
        self._buffer: list[str] = []
        self._retry_count: int = 0
        self._injected_reminders: list[str] = []
        self._interrupts: list[TtsrInterrupt] = []

    @property
    def retry_cap(self) -> int:
        return self._retry_cap

    @property
    def retry_count(self) -> int:
        return self._retry_count

    @property
    def buffer_text(self) -> str:
        return "".join(self._buffer)

    @property
    def injected_reminders(self) -> tuple[str, ...]:
        return tuple(self._injected_reminders)

    @property
    def interrupts(self) -> tuple[TtsrInterrupt, ...]:
        return tuple(self._interrupts)

    def reset_stream(self) -> None:
        """Clear streamed text buffer for a clean generation retry while preserving retry step count."""
        self._buffer.clear()

    def feed(self, chunk: str) -> TtsrInterrupt | None:
        """Append a streamed chunk and check all enabled rules incrementally."""
        if chunk:
            self._buffer.append(str(chunk))
        accumulated = self.buffer_text
        for rule in self._rules:
            hit = rule.evaluate(accumulated)
            if hit is None:
                continue
            condition_kind, excerpt = hit
            self._retry_count += 1
            can_retry = self._retry_count <= self._retry_cap
            injected = format_ttsr_reminder(rule.rule_id, rule.reminder)
            if injected not in self._injected_reminders:
                self._injected_reminders.append(injected)
            interrupt = TtsrInterrupt(
                rule_id=rule.rule_id,
                reason=f"ttsr rule {rule.rule_id!r} triggered ({condition_kind})",
                reminder=rule.reminder,
                injected_context=injected,
                retry=can_retry,
                retry_step=self._retry_count,
                retry_cap=self._retry_cap,
                matched_excerpt=excerpt,
                condition_kind=condition_kind,
            )
            self._interrupts.append(interrupt)
            return interrupt
        return None

    def build_retry_context(
        self,
        base_context: Sequence[dict[str, Any]] | None = None,
        *,
        role: str = "system",
    ) -> list[dict[str, Any]]:
        """Return a new context message list with injected TTSR reminder(s) appended for retry."""
        messages = [dict(m) for m in (base_context or ())]
        for reminder in self._injected_reminders:
            messages.append({"role": role, "content": reminder})
        return messages


class TtsrEngine:
    """Registry and factory for lightweight TTSR stream monitoring sessions."""

    def __init__(
        self,
        rules: Sequence[TtsrRule] = (),
        *,
        retry_cap: int = DEFAULT_TTSR_RETRY_CAP,
    ) -> None:
        self._retry_cap = _validate_retry_cap(retry_cap)
        self._rules: list[TtsrRule] = []
        for rule in rules:
            self.register_rule(rule)

    @property
    def retry_cap(self) -> int:
        return self._retry_cap

    def register_rule(self, rule: TtsrRule) -> TtsrRule:
        if not isinstance(rule, TtsrRule):
            raise TypeError(f"expected TtsrRule, got {type(rule).__name__}")
        self._rules = [r for r in self._rules if r.rule_id != rule.rule_id]
        self._rules.append(rule)
        return rule

    def unregister_rule(self, rule_id: str) -> bool:
        before = len(self._rules)
        self._rules = [r for r in self._rules if r.rule_id != rule_id]
        return len(self._rules) != before

    def list_rules(self) -> tuple[TtsrRule, ...]:
        return tuple(self._rules)

    def create_session(self, *, retry_cap: int | None = None) -> TtsrStreamSession:
        cap = self._retry_cap if retry_cap is None else _validate_retry_cap(retry_cap)
        return TtsrStreamSession(self._rules, retry_cap=cap)

    def check_text(self, text: str, *, retry_cap: int | None = None) -> TtsrInterrupt | None:
        session = self.create_session(retry_cap=retry_cap)
        return session.feed(text)


__all__ = [
    "DEFAULT_TTSR_RETRY_CAP",
    "TtsrEngine",
    "TtsrInterrupt",
    "TtsrRule",
    "TtsrStreamSession",
    "format_ttsr_reminder",
]
