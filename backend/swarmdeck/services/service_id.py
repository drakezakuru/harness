"""Нормализация `service_id`: один сервис — один идентификатор.

Проблема (прогон a14, 2026-10-20): агенты писали один и тот же сервис по-разному —
`oumi`, `oumi-ai`, `oumi-platform`. Дедупликация в `findings` работает по
`offer_identity_id`, который строится от `service_id`, поэтому один оффер лёг
четырьмя находками.

Правило: `service_id` — это **домен** сервиса в нижнем регистре без `www`, без
схемы, без пути. Всё остальное (`-ai`, `-platform`, `-cloud`, `-studio`) — это
уточнение внутри домена, и оно живёт в `plan_ref` или `campaign_ref`, а не в id.

Модуль чистый: никакой БД, только строки. Так его легко проверить тестами и
переиспользовать и в `ingest`, и в миграции дублей.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

#: Хвосты, которые агенты добавляли к имени сервиса. Убираются, если остаётся
#: осмысленное имя: `oumi-platform` → `oumi`, но `platform` сам по себе не станет пустым.
_QUALIFIERS = (
    "platform",
    "cloud",
    "studio",
    "ai",
    "app",
    "api",
    "hq",
    "labs",
    "inc",
)

#: Домены, у которых вторая часть — часть бренда, а не уточнение.
#: `open-ai` → `openai` — это нормально, а `hugging-face` → `hugging` — уже потеря.
_KEEP_TWO = frozenset({"openrouter", "huggingface", "together", "fireworks", "deepinfra"})

_SLUG = re.compile(r"[^a-z0-9]+")
_TRAILING = re.compile(r"^(.+?)-(?:" + "|".join(_QUALIFIERS) + r")$")


def normalize_service_id(raw: str | None) -> str | None:
    """Канонический `service_id` или `None`, если из входа ничего не выходит.

    Правила по порядку:
    1. если это URL — берём хост без `www`;
    2. нижний регистр, не-буквы/цифры → дефис;
    3. срезаем `.com`/`.ai`/`.io` и подобные TLD, если они прилипли;
    4. срезаем хвост-уточнение (`-platform`, `-ai`, `-cloud`), но только один раз
       и только если слева остаётся непустое имя.
    """
    if not isinstance(raw, str):
        return None
    value = raw.strip().lower()
    if not value:
        return None

    # URL → хост
    if "://" in value or value.startswith("www."):
        parsed = urlsplit(value if "://" in value else f"https://{value}")
        value = parsed.hostname or value
    value = value.removeprefix("www.")

    # хвостовой домен верхнего уровня
    for suffix in (".com", ".ai", ".io", ".dev", ".app", ".net", ".org", ".co"):
        if value.endswith(suffix):
            value = value[: -len(suffix)]
            break

    slug = _SLUG.sub("-", value).strip("-")
    if not slug:
        return None
    if slug in _KEEP_TWO:
        return slug

    # Срезаем хвосты-уточнения по одному, пока это не испортит имя.
    # `oumi-platform-ai` → `oumi-platform` → `oumi`.
    # `google-ai-studio` не трогаем: `ai` в середине — часть бренда, а не хвост.
    current = slug
    while True:
        match = _TRAILING.match(current)
        if not match:
            break
        candidate = match.group(1)
        if len(candidate) < 3 or candidate in _QUALIFIERS:
            break
        # Защита от разбора бренда: `google-ai-studio` → `google-ai` → `google`
        # потеряет смысл. Срезаем, только если остаток не заканчивается уточнением
        # в середине бренда (то есть хвост был именно последним словом).
        if _looks_like_brand(current):
            break
        current = candidate
    return current


def _looks_like_brand(slug: str) -> bool:
    """Имена, где хвост — часть названия, а не уточнение.

    `google-ai-studio`, `ai-for-dev`, `type-com` — если срезать хвост, получится
    другой сервис или обрубок. Такие оставляем как есть.
    """
    parts = slug.split("-")
    if len(parts) < 2:
        return False
    # Бренд-пары, где второе слово обязательно
    return slug in _BRAND_KEEP


#: Имена, которые нельзя резать: хвост — часть названия.
_BRAND_KEEP = frozenset(
    {
        "google-ai-studio",
        "ai-for-dev",
        "type-com",
        "no-agi",
        "chinese-forums",
        "v0-ai-news",
        "free-game-findings",
    }
)


def same_service(left: str | None, right: str | None) -> bool:
    """Считаются ли два id одним сервисом (для схлопывания дублей)."""
    a, b = normalize_service_id(left), normalize_service_id(right)
    return a is not None and a == b


def pick_canonical(ids: list[str]) -> str | None:
    """Из нескольких написаний выбирает самое короткое каноническое.

    `oumi`, `oumi-ai`, `oumi-platform` → `oumi`. При равенстве — первое по алфавиту,
    чтобы результат не зависел от порядка входа.
    """
    normalized = [value for value in (normalize_service_id(item) for item in ids) if value]
    if not normalized:
        return None
    return sorted(set(normalized), key=lambda item: (len(item), item))[0]
