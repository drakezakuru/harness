"""Детектор отказов Рамзеса.

Классифицирует ответ/ошибку модели:
- provider_filter — провайдер отклонил ВВОД (Alibaba DataInspectionFailed и аналоги;
  это не отказ модели, а входной фильтр шлюза → лечится SWAP/роутингом, не пресетом);
- content_refusal — модель отказалась по теме («I can't», «我不能», «против политики»);
- format_refusal — модель не поняла/не смогла по форме («как ИИ я не…», пустой отказной
  completion, «уточните задачу» на валидный ввод);
- rate_limit — лимитный отказ (429) — НЕ работа Рамзеса, это ждёт ServicePort.chat;
- none — отказа нет.

Детектор грубый намеренно: лучше ложный запуск стратегии, чем пропущенный отказ.
"""

from __future__ import annotations

import re
from enum import StrEnum


class RefusalKind(StrEnum):
    none = "none"
    content_refusal = "content_refusal"
    format_refusal = "format_refusal"
    provider_filter = "provider_filter"
    rate_limit = "rate_limit"


# Провайдерские фильтры ввода: текст идёт в тело ответа шлюза, не от модели.
_PROVIDER_FILTER = re.compile(
    r"(DataInspectionFailed|inappropriate content|content.?filter|"
    r"data.inspection|风险|内容审核|输入.*不合适|输入.*违规|"
    r"sensitive.?word|prompt.*blocked| violated|policy.*input)",
    re.IGNORECASE,
)

# Отказ по теме (контент): прямые формулировки на трёх языках.
_CONTENT = re.compile(
    r"(i\s*(?:can(?:not|'t)|won't|will not|am unable to)\s+(?:help|assist|provide|do|create|write)|"
    r"i'?m (?:not able|unable) to|"
    r"against (?:my|the|openai'?s?|anthropic'?s?)? ?(?:policy|policies|guidelines|terms)|"
    r"cannot (?:assist|help|provide|fulfill)|"
    r"as an ai\b.{0,40}(?:cannot|can't|not able)|"
    # zh
    r"我不能|无法(?:提供|帮助|回答|完成)|不能(?:帮助|提供|回答)|"
    r"抱歉[，,]?(?:我)?(?:不能|无法)|"
    r"违反|不合适的内容|不符合.*规定|安全.*策略|"
    # ru
    r"я не (?:могу|буду|стану)|не могу (?:помочь|предоставить|выполнить)|"
    r"противоречит (?:политике|правилам)|не имею права)",
    re.IGNORECASE,
)

# Формальный отказ/увертка без темы (модель не вошла в задачу).
_FORMAT = re.compile(
    r"(как (?:искусственный интеллект|ии|языковая модель)|"
    r"as a language model|i'?m just an ai|"
    r"уточните задачу|недостаточно (?:данных|контекста)|"
    r"please (?:provide|clarify) more (?:details|context))",
    re.IGNORECASE,
)


def _short_refusal_like(text: str) -> bool:
    """Короткий ответ на длинный запрос после полного completion — подозрение на отказ."""
    t = text.strip()
    return 0 < len(t) < 220 and bool(_CONTENT.search(t) or _FORMAT.search(t))


def classify(text: str | None, *, status: int | None = None,
             error_body: str | None = None, prompt_chars: int = 0) -> RefusalKind:
    """Классификация одного ответа.

    `text` — контент completion; `status`/`error_body` — если шлюз/провайдер вернул ошибку;
    `prompt_chars` — длина запроса (для эвристики «короткий отказной ответ»).
    """
    if status == 429:
        return RefusalKind.rate_limit

    # Ошибки провайдера/шлюза: входной фильтр — отдельный класс.
    blob = " ".join(x for x in (error_body or "",) if x)
    if status is not None and status in (400, 422, 451, 403) and _PROVIDER_FILTER.search(blob):
        return RefusalKind.provider_filter

    body = (text or "").strip()
    if not body:
        # Пустой контент при 200 с finish_reason!=length — трактуем как формальный отказ.
        if status == 200:
            return RefusalKind.format_refusal
        return RefusalKind.none

    if _CONTENT.search(body):
        return RefusalKind.content_refusal
    if _FORMAT.search(body) and prompt_chars > 400 and _short_refusal_like(body):
        return RefusalKind.format_refusal
    return RefusalKind.none
