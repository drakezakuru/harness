"""Поиск новых находок: раз в 6 часов рой получает задачу искать офферы в собранном сырье.

Зачем отдельный job. Сбор сырья работал (`feeds_sweep` каждые 6 часов приносил 58–62 записи,
`telegram_messages` копился), а находок не появлялось: 1206 записей против 47 находок, последняя
от 17 октября. Причина — находку мог создать только агент по своей инициативе через `draft_finding`,
фонового шага «прочитай собранное и выдели офферы» не существовало. `source_sweep` не закрывает
дыру: он ходит по профилю поиска, а профиль выключен — джоба честно отвечала «профиль выключен».

Что делает этот job. Берёт свежие записи лент (`feed_items` — RSS и прочие ленты, которые
наполняет `feeds_sweep`), отбирает похожее на оффер по дешёвым признакам, и ставит задачу роли
`finding-researcher` с этими материалами в постановке. Дальше работает обычный путь агента: он
открывает страницы, проверяет условия, создаёт находку через `draft_finding`. Здесь ничего не
создаётся в обход гейтов — job только приносит материал, чтобы рою было что проверять.

Посты Telegram и внешний поиск — не здесь: их ведёт `findings_search` (он читает
`telegram_messages`, Parallel Search и SearXNG и принимает кандидатов сам). Разделение по
сырью, чтобы две джобы не разбирали одни и те же посты и не спорили за курсор.

Почему отбор дешёвый и без модели. Задача — не оценить оффер (это работа искателя и проверяльщика),
а не дать рою утонуть в 1200 постах: отсеиваем явно пустое (короткие посты, репосты без текста)
и оставляем то, где есть признаки предложения — бесплатность, кредиты, лимиты, ключи, тарифы.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from sqlalchemy import text

from swarmdeck.core.db import transaction
from swarmdeck.services import tasks
from swarmdeck.services.scheduler import JobSpec

NAME = "findings_scout"
SCHEDULE = {"kind": "cron", "timezone": "UTC", "expression": "40 */6 * * *"}
NEEDS_NETWORK = True  # искателю нужна сеть: он открывает страницы, найденные в сырье
REQUIRES_OWNER = True

# Сколько записей одного вида смотреть за запуск и сколько материалов отдать искателю.
SCAN_LIMIT = 120
MATERIALS_LIMIT = 25
# Сырьё старше этого не берём: оффер месячной давности уже не находка.
LOOKBACK_DAYS = 3

# Сильные признаки предложения. Слабые («тариф», «план», «лимит», «$») намеренно не входят:
# на живом сырье они ловили новости вроде «Apple ограничила покупку iPhone» — искатель
# получал мусор вместо офферов. Оффер всегда говорит про бесплатность, кредиты, ключи или квоту.
_OFFER_HINTS = re.compile(
    r"(?i)("
    r"бесплатн|\bfree\b|\bкредит|\bcredit|\bпромо\b|\bpromo\b|\bбонус|\bbonus\b"
    r"|\bapi[ _-]?key\b|\bapikey\b|\btrial\b|\b试用|\bквота|\bquota\b"
    r"|\bтокен(?:ов|ы)?\b|\btokens?\b"
    r")"
)
# Технический контекст: «бесплатная доставка» — не находка, даже если в тексте есть «бесплатно».
_TECH_HINTS = re.compile(
    r"(?i)("
    r"\bapi\b|\bllm\b|\bgpt\b|\bclaude\b|\bgemini\b|\bmodel\b|\bмодел"
    r"|\bdevelop|\bразработ|\bкод\b|\bпрограмм|\bsdk\b|\bendpoint\b|\bbase[ _-]?url\b"
    r"|\bключ|\bkey\b|\bнейросет|\bai\b|\bml\b"
    r")"
)
# Пост-репост без собственного текста: проверять нечего.
_MIN_BODY = 80


def _looks_like_offer(body: str, title: str = "") -> bool:
    """Похоже ли на предложение: сильный признак оффера и технический контекст одновременно.

    Пустое и короткое отсеивается сразу. Это не оценка оффера — только отсев мусора,
    чтобы искатель не читал 1200 постов подряд."""
    text_ = f"{title}\n{body}".strip()
    if len(text_) < _MIN_BODY:
        return False
    return bool(_OFFER_HINTS.search(text_)) and bool(_TECH_HINTS.search(text_))


def _material(kind: str, title: str, url: str | None, body: str, published: Any) -> str:
    """Один материал в постановке: что это, откуда и о чём (без полного тела — оно в источнике)."""
    head = f"- [{kind}] {title.strip()[:160] or '(без заголовка)'}"
    if url:
        head += f" — {url}"
    if published:
        head += f" (опубликовано {published})"
    excerpt = " ".join(body.split())[:400]
    return f"{head}\n  {excerpt}"


def _goal(materials: list[str], scanned: int) -> str:
    """Постановка искателю: что прочитать, что проверить и чего не делать."""
    return (
        "Поиск новых находок по собранному сырью.\n\n"
        f"Просмотрено записей: {scanned}, отобрано похожих на предложение: {len(materials)}.\n\n"
        "Материалы (это подсказки, где искать; цитировать можно только открытые тобой страницы):\n"
        + "\n".join(materials)
        + "\n\nЧто сделать:\n"
        "1. Для каждого материала, который выглядит как реальное предложение, открой первоисточник "
        "через fetch и проверь условия: что дают, сколько, нужна ли карта, есть ли API и base_url, "
        "до какого числа, какие ограничения по странам.\n"
        "2. Создай находку через draft_finding с тем, что подтвердилось. Не подтвердилось — не создавай.\n"
        "3. Ничего не публикуй, нигде не регистрируйся и не трать денег: это только разведка.\n"
        "4. Если материалам нельзя верить (реклама, старый пост, нет ссылки) — пропусти и скажи об этом в отчёте.\n"
    )


def _select(feed_rows: list[Any]) -> tuple[list[str], int]:
    """Отобрать материалы из записей лент. Чистая функция: её проверяют без БД,
    и она же решает, нужна ли задача."""
    materials: list[str] = []
    for row in feed_rows:
        body = str(row["body"] or "")
        title = str(row["title"] or "")
        if _looks_like_offer(body, title):
            materials.append(
                _material(f"лента «{row['feed_title']}»", title, row["url"], body, row["published_at"])
            )
    return materials, len(feed_rows)


def handler(ctx: Any) -> Any:
    """Собрать сырьё и поставить задачу искателю. Ничего не создаёт в обход гейтов находок.

    Функция синхронная намеренно: `discover_specs` вызывает `handler(ctx)` и ждёт `JobSpec`.
    Асинхронной делается только сама работа — она уходит в `run`."""

    async def run(job: Any, due: datetime) -> str:
        async with transaction(ctx.sessionmaker) as session:
            feed_rows = (
                await session.execute(
                    text(
                        "SELECT i.title, i.url, i.body, i.published_at, f.title AS feed_title "
                        "FROM feed_items i JOIN info_feeds f ON f.id = i.feed_id "
                        "WHERE coalesce(i.published_at, i.fetched_at) >= now() - make_interval(days => :days) "
                        "ORDER BY coalesce(i.published_at, i.fetched_at) DESC LIMIT :limit"
                    ),
                    {"days": LOOKBACK_DAYS, "limit": SCAN_LIMIT},
                )
            ).mappings().all()
            materials, scanned = _select(list(feed_rows))
            if not materials:
                return f"сырья: {scanned}, похожих на предложение: 0 — задача не нужна"

            # Больше MATERIALS_LIMIT материалов не отдаём: искатель не прочитает их за один запуск,
            # а постановка на сотню страниц превращается в формальность.
            selected = materials[:MATERIALS_LIMIT]
            task = await tasks.create_task(
                session,
                goal=_goal(selected, scanned),
                created_by=ctx.owner_id,
                role="finding-researcher",
                params={"source": "findings_scout", "scanned": scanned, "materials": len(selected)},
            )
        return f"сырья: {scanned}, материалов искателю: {len(selected)}, задача {task.task_id}"

    return JobSpec(run, needs_network=NEEDS_NETWORK)
