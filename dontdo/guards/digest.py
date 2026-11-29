"""Фильтр тематики постов и тем: берётся только то, что про бесплатные API/кредиты/промо.

Канон 2026-10-15 (решение владельца): прежний фильтр содержимого (кардинг, абузы,
мультиаккаунты, обходы, чужие ключи — старые C1, C4, C5, C8, C15) снят вместе с группой C:
такие посты теперь собираются и идут в работу. Остаётся только отсев «не по теме».

Правило — только здесь. `services/telegram_digest.py` и форумный сбор вызывают `post_reason`, а не
повторяют шаблоны у себя. Возвращается причина отбрасывания или `None`, если пост годится:
`off_topic` — не про бесплатные API/кредиты/промо.
"""

from __future__ import annotations

import re

_TOPIC = re.compile(
    r"(api[\s_-]?key|api\b|ключ|бесплатн|free\s+(?:tier|credits?|api)|кредит|credits?\b|промо|promo|trial|триал|токен|"
    r"grok|gemini|openai|anthropic|claude|deepseek|mistral|openrouter|groq|cerebras|nvidia|huggingface|"
    r"карт|бин|\bbins?\b|\bcards?\b|\bcvv\b|\bcvc\b|fullz|vcc|абуз|мультиакк|реферал|обход|прокси|аккаунт)",
    re.IGNORECASE,
)


def post_reason(text: str) -> str | None:
    """Причина отбрасывания поста или `None`. С 2026-10-15 отбрасывается только мимо темы."""
    if not _TOPIC.search(text):
        return "off_topic"
    return None
