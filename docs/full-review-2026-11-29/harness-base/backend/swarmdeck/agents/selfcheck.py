"""L10-SMALL-QUALITY: самопроверка результата перед финалом малого агента и честная таксономия провалов.

Шаг verify: агент перечитывает требование задачи (критерии) и проверяет результат — что сделано, чем проверено,
что не вышло, следующий шаг. Критерии не выполнены (или проверка не выполнена) — итог `partial` с причиной,
а не `completed`. У каждого `partial`/`failed` есть причина и категория провала; категория видна в журнале
и уносится в ограничениях результата задачи (`failure_kind=…`) для автопилота.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

FAILURE_KINDS = ("validation", "tool", "timeout", "unknown")

# Причины, которые назначает сам сервер (цикл/исполнитель), а не модель.
_KIND_BY_DETAIL = {
    "step_limit": "timeout",
    "timeout": "timeout",
    "model_protocol": "validation",
    "checkpoint_invalid": "validation",
    "verify_missing": "validation",
    "verify_unmet": "validation",
    "no_reason": "validation",
    "operation_unknown": "unknown",
    "executor_error": "unknown",
}
_FORCED_DETAILS = frozenset(_KIND_BY_DETAIL) - {"verify_unmet"}

MAX_CRITERIA = 6
MAX_ITEMS = 6
MAX_ITEM_CHARS = 160
MAX_CRITERION_CHARS = 200
MAX_NEXT_STEP_CHARS = 200
MAX_REASON_CHARS = 300


class SelfCheckError(ValueError):
    """Самопроверка не соответствует контракту; текст безопасен для возврата модели."""


def classify_failure(detail: str | None) -> str:
    """Таксономия провала: validation/tool/timeout/unknown. Нераспознанная причина — unknown, не «успех»."""
    head = (detail or "").split(":", 1)[0].strip()
    return _KIND_BY_DETAIL.get(head, "unknown")


def failure_kind_marker(kind: str) -> str:
    return f"failure_kind={kind}"


def kind_from_limitations(limitations: Iterable[str]) -> str | None:
    """Категория провала из ограничений результата: явный маркер `failure_kind=…`, иначе известная серверная причина."""
    marker: str | None = None
    known: str | None = None
    for item in limitations:
        text = item.strip()
        if text.startswith("failure_kind="):
            value = text.split("=", 1)[1].strip()
            if value in FAILURE_KINDS:
                marker = value
            continue
        head = text.split(":", 1)[0].strip()
        if known is None and head in _KIND_BY_DETAIL:
            known = _KIND_BY_DETAIL[head]
    return marker or known


def forced_kind(limitations: Iterable[str]) -> str | None:
    """Категория серверной причины (лимит шагов, протокол, чекпоинт, таймаут): модель её не переклассифицирует."""
    for item in limitations:
        head = item.split(":", 1)[0].strip()
        if head in _FORCED_DETAILS:
            return _KIND_BY_DETAIL[head]
    return None


def _items(raw: Any, name: str, *, limit: int, required: bool) -> list[str]:
    if raw is None and not required:
        return []
    if not isinstance(raw, list) or len(raw) > limit or not all(isinstance(v, str) and v.strip() and len(v) <= MAX_ITEM_CHARS for v in raw):
        raise SelfCheckError(f"{name}: список непустых строк до {MAX_ITEM_CHARS} символов (до {limit})")
    return [v.strip() for v in raw]


def validate_self_check(raw: Any) -> dict[str, Any]:
    """Строгий разбор самопроверки: лишние поля, пустые критерии и «не выполнено» без причины/категории — отказ."""
    if not isinstance(raw, dict):
        raise SelfCheckError("self_check: нужен объект")
    allowed = {"criteria", "done", "verified_by", "failed", "next_step", "met", "reason", "failure_kind"}
    if set(raw) - allowed:
        raise SelfCheckError("self_check: лишние поля")
    criteria = raw.get("criteria")
    if not isinstance(criteria, list) or not 1 <= len(criteria) <= MAX_CRITERIA or not all(
        isinstance(v, str) and v.strip() and len(v) <= MAX_CRITERION_CHARS for v in criteria
    ):
        raise SelfCheckError(f"criteria: 1–{MAX_CRITERIA} критериев из требования задачи (до {MAX_CRITERION_CHARS} символов)")
    done = _items(raw.get("done"), "done", limit=MAX_ITEMS, required=True)
    verified_by = _items(raw.get("verified_by"), "verified_by", limit=MAX_ITEMS, required=True)
    failed = _items(raw.get("failed"), "failed", limit=MAX_ITEMS, required=True)
    next_step = raw.get("next_step")
    if not isinstance(next_step, str) or len(next_step) > MAX_NEXT_STEP_CHARS:
        raise SelfCheckError(f"next_step: строка до {MAX_NEXT_STEP_CHARS} символов (пустая — «не требуется»)")
    met = raw.get("met")
    if not isinstance(met, bool):
        raise SelfCheckError("met: true или false — выполнены ли критерии задачи")
    reason = raw.get("reason", "")
    if not isinstance(reason, str) or len(reason) > MAX_REASON_CHARS:
        raise SelfCheckError(f"reason: строка до {MAX_REASON_CHARS} символов")
    reason = reason.strip()
    kind = raw.get("failure_kind")
    if kind is not None and kind not in FAILURE_KINDS:
        raise SelfCheckError("failure_kind: validation, tool, timeout или unknown")
    if not met:
        if not reason:
            raise SelfCheckError("met=false требует reason: что именно не выполнено")
        if kind is None:
            raise SelfCheckError("met=false требует failure_kind: validation, tool, timeout или unknown")
    return {
        "criteria": [v.strip() for v in criteria], "done": done, "verified_by": verified_by, "failed": failed,
        "next_step": next_step.strip(), "met": met, "reason": reason, "failure_kind": kind,
    }


def render_self_check(check: dict[str, Any]) -> str:
    """Короткий структурный отчёт: что сделано, чем проверено, что не вышло, следующий шаг. Без простыней."""
    lines = ["Самопроверка: критерии " + ("выполнены" if check["met"] else "НЕ выполнены")]
    lines.append("Сделано: " + ("; ".join(check["done"]) or "ничего"))
    lines.append("Проверено: " + ("; ".join(check["verified_by"]) or "нечем"))
    lines.append("Не вышло: " + ("; ".join(check["failed"]) or "ничего"))
    lines.append("Следующий шаг: " + (check["next_step"] or "не требуется"))
    if check["reason"]:
        lines.append("Причина: " + check["reason"])
    if check["failure_kind"]:
        lines.append("Категория провала: " + check["failure_kind"])
    return "\n".join(lines)


def verify_outcome(outcome: str, check: dict[str, Any]) -> tuple[str, str | None, str | None]:
    """Шаг verify по критериям задачи: непроверенный или невыполненный результат — partial с причиной, не completed."""
    if outcome == "completed":
        if not check["met"]:
            return "partial", check["reason"], check["failure_kind"] or "validation"
        if not check["verified_by"]:
            return "partial", "проверка не выполнена: в self_check нет «чем проверено» (verified_by)", "validation"
        return "completed", None, None
    return outcome, check["reason"] or None, check["failure_kind"]


def verify_request(goal: str) -> str:
    """Шаг verify перед финалом: требование перечитывается вслух, результат проверяется по его критериям."""
    return (
        "Шаг verify перед завершением: перечитай требование задачи и проверь результат по его критериям.\n"
        f"Требование: {goal}\n"
        "Повтори finish с полем self_check: criteria (критерии из требования), done (что сделано), "
        "verified_by (чем проверено: команды, страницы, наблюдения), failed (что не вышло), next_step (следующий шаг), "
        "met (выполнены ли критерии); если не выполнено — reason (причина) и failure_kind (validation|tool|timeout|unknown). "
        "Коротко, без простыней. Если критерии не выполнены, итог будет partial с причиной, не completed; "
        "finish без self_check тоже станет partial."
    )
