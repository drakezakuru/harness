"""Deterministic role router (`ROL-07`) across the local 6+4 review/client catalog."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from harness.safety import redact
from harness.subagent_registry import SubagentRegistry, default_registry

ROUTER_CANDIDATES: tuple[str, ...] = (
    "critic-general",
    "critic-adversarial",
    "reviewer",
    "security-auditor",
    "qa-engineer",
    "idea-architect",
    "client-first-run",
    "client-impatient",
    "client-accessibility",
    "client-maintainer",
)

_KEYWORD_RULES: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("security", "auth", "token", "secret", "path", "traversal", "symlink", "ssrf", "permission", "парол", "секрет", "доступ"),
     "security-auditor", "security or boundary-sensitive task"),
    (("test", "pytest", "vitest", "regression", "qa", "flaky", "тест", "регресс", "провер"),
     "qa-engineer", "verification and test coverage"),
    (("ui", "a11y", "keyboard", "focus", "narrow", "tab", "aria", "экран", "доступност", "кнопк"),
     "client-accessibility", "keyboard, focus, and UI ergonomics"),
    (("onboard", "first", "setup", "init", "install", "readme", "перв", "установ"),
     "client-first-run", "first-run onboarding experience"),
    (("slow", "latency", "friction", "timeout", "ux", "клиент", "трени"),
     "client-impatient", "responsiveness and workflow friction"),
    (("idea", "design", "brainstorm", "option", "архитект", "иде"),
     "idea-architect", "design alternatives and exploration"),
    (("refactor", "cleanup", "maintain", "debt", "schema", "рефактор", "поддерж"),
     "client-maintainer", "long-term maintainability"),
    (("bug", "crash", "race", "corrupt", "fail", "баг", "гонк", "сбой"),
     "critic-adversarial", "failure modes and race conditions"),
)


@dataclass(frozen=True)
class RoleRouteDecision:
    roles: tuple[str, ...]
    brief: str
    reasons: dict[str, str]


def route_roles(
    goal: str,
    files: Sequence[str] = (),
    *,
    registry: SubagentRegistry | None = None,
    cap: int = 4,
) -> RoleRouteDecision:
    """Deterministically select up to `min(cap, 4)` spawnable review roles and a redacted public brief."""
    reg = registry or default_registry()
    effective_cap = max(1, min(int(cap), 4))
    text = (goal + "\n" + " ".join(files)).casefold()

    selected: list[str] = []
    reasons: dict[str, str] = {}

    for keywords, role_name, reason in _KEYWORD_RULES:
        if len(selected) >= effective_cap:
            break
        if role_name in selected or not reg.has(role_name):
            continue
        spec = reg.get(role_name)
        if not spec.spawnable:
            continue
        if any(kw in text for kw in keywords):
            selected.append(role_name)
            reasons[role_name] = reason

    for fallback in ("critic-general", "reviewer", "qa-engineer"):
        if len(selected) >= effective_cap:
            break
        if fallback not in selected and reg.has(fallback) and reg.get(fallback).spawnable:
            selected.append(fallback)
            reasons[fallback] = "baseline independent review"

    safe_goal = redact(goal).strip().splitlines()[0][:140] if goal.strip() else "задача"
    brief = redact(f"Роли ({len(selected)}): {', '.join(selected)} — цель: {safe_goal}")
    return RoleRouteDecision(roles=tuple(selected), brief=brief, reasons=reasons)
