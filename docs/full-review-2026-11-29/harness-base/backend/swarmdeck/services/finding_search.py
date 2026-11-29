"""Фоновый поиск новых находок: посты Telegram + Parallel Search + запасной поисковик.

Почему модуль появился (2026-10-20): джобы поиска находок не было вообще. `feeds_sweep` собирал
посты, `findings_followup` заводил задачи проверки, но только на УЖЕ существующие находки
(`status='new'`), а роль `finder` в расписании не участвовала. В итоге в `telegram_messages`
накопилось 1606 постов, в `feed_items` — 1206 записей, а находок было 47 и все старые.

Модуль не изобретает данные: сумма берётся только из текста источника, неизвестное остаётся
`unknown`/`None`, а проверка условий (`verified_live`) не выставляется вовсе — доказательств
страницы оффера у фонового поиска нет, поэтому карточка честно остаётся `unconfirmed`.

Дедупликация — не своя: кандидаты сводятся к одному на сервис внутри прохода, а окончательно
дубли схлопывает `findings.ingest_finding` по `offer_identity_id` и материальному дайджесту.
`service_id` нормализуется `service_id.normalize_service_id`, иначе один сервис ложился бы
находками `oumi`, `oumi-ai`, `oumi-platform`.

Источники:
1. `telegram_messages` — посты, которых поиск ещё не видел (отметка — курсор `finder:telegram`
   в `source_cursors`: пара «время наблюдения + id», чтобы пост, пришедший позже с тем же
   временем, не потерялся);
2. Parallel Search — инструмент реестра `parallel-search` (адаптер `parallel_search`): платный
   вызов через допуск и резерв бюджета, как у любого другого инструмента;
3. SearXNG (`SWARMDECK_SEARCH_URL`) — резерв, когда Parallel недоступен или не настроен.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import and_, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import redact_text
from swarmdeck.core.crypto import CryptoConfigurationError, CryptoKeyRing, read_external_key
from swarmdeck.core.db import transaction
from swarmdeck.core.models.source_items import SourceCursorRow
from swarmdeck.core.models.telegram import TelegramMessage
from swarmdeck.gateway import tool_adapters as ta
from swarmdeck.gateway.safe_fetch import SystemResolver
from swarmdeck.gateway.search_searxng import SearxngSearch
from swarmdeck.services import credentials, findings, paid_calls, tool_registry
from swarmdeck.services.credentials import CredentialPurpose
from swarmdeck.services.service_id import normalize_service_id
from swarmdeck.wire.c06_budget import BudgetScope
from swarmdeck.wire.c10_findings import IngestKind
from swarmdeck.wire.enums import OperationKind, OperationSafety
from swarmdeck.wire.errors import SwarmError

log = logging.getLogger("swarmdeck.finding_search")

#: Отметка обработанных постов Telegram. Отдельная запись в `source_cursors`, а не новая таблица:
#: таблица потребовала бы миграции, а курсор уже даёт «не обработанные ранее» без DDL.
TELEGRAM_CURSOR_REF = "finder:telegram"
#: Тип синтетического источника. `finder:telegram` — не канал, а отметка чтения, поэтому `web`
#: (допустимые значения ограничения: web/telegram/lolz).
TELEGRAM_CURSOR_TYPE = "web"

#: Сколько постов просматривать за проход. Потолок нужен, чтобы джоба укладывалась в слот:
#: накопленный хвост доезжает следующими запусками, а не одной долгой транзакцией.
MESSAGE_LIMIT = 200
#: Посты старше этого срока отметку двигают, но карточек не дают. Срок хранения находок — 30 дней
#: (`findings.RETENTION`): акция из поста полугодовой давности к моменту находки уже истекла, а
#: карточка «нашли бесплатные кредиты, которых нет» — хуже, чем отсутствие карточки.
MAX_POST_AGE = timedelta(days=30)
#: Потолок карточек за проход: каждый кандидат — это ревизия, событие и запись в журнале.
CANDIDATE_LIMIT = 120

#: Запросы Parallel Search. Формулировки владельца: бесплатные кредиты, промокоды, пробный хостинг.
PARALLEL_QUERIES: tuple[str, ...] = ("free api credits", "promo code free tier", "free hosting trial")

# Отдельный проход по .ai-доменам: там живут ИИ-стартапы с free tier, которых нет
# в общих подборках. Оператор `site:` поддерживают движки SearXNG; это дешевле, чем
# держать список стартапов и обходить его вручную.
AI_QUERIES: tuple[str, ...] = (
    "free tier api credits site:.ai",
    "free trial no credit card site:.ai",
    "free api key signup site:.ai",
    "free tokens llm site:.ai",
)
#: Сколько результатов брать на один запрос.
RESULTS_PER_QUERY = 10

ACTOR = "finding-search"  # автор в журнале доступа к ключу и в учёте расхода

#: Область рабочего процесса: у фонового поиска нет задачи агента, поэтому операция
#: привязывается к области, а не к `task_id` (ограничение `ck_external_operations_scope`).
WORKFLOW_SCOPE = "finding_search"

#: Область доказательств для черновика. `ingest_finding` требует `task_id`, но использует его
#: только чтобы отобрать доказательства ЭТОЙ задачи. Доказательств у фонового поиска нет
#: (`evidence_ids=[]`), задачи-строки не создаётся — иначе каждая джоба плодила бы задачу в
#: очереди агентов. Идентификатор стабилен, чтобы повтор прохода попал в ту же область.
EVIDENCE_SCOPE_NAMESPACE = uuid.UUID("6f2c9a1e-2f2f-5b7a-9a37-0b6f0d0e1a11")

#: Профиль-источник для карточки. `findings` хранит список профилей, но не требует, чтобы профиль
#: существовал: фоновый поиск не идёт «по профилю владельца», это его собственный источник.
BACKGROUND_PROFILE_REF = uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/finding-search/profile")

#: Хосты, ссылка на которые не является страницей оффера: соцсети, мессенджеры, видео.
#: Без этого списка «оффером» становился бы пост в канале со ссылкой на сам канал.
_NOT_OFFER_HOSTS = frozenset(
    {
        "t.me", "telegram.me", "telegram.org", "x.com", "twitter.com", "youtube.com", "youtu.be",
        "discord.gg", "discord.com", "linkedin.com", "facebook.com", "instagram.com", "reddit.com",
        "medium.com", "t.me/s", "threads.net", "tiktok.com",
    }
)

#: Признаки предложения: без хотя бы одного слова пост — не находка, а обычная болтовня канала.
_OFFER_WORDS = re.compile(
    r"(?i)\b(?:free|credits?|promo|promocode|coupon|trial|giveaway|bonus|api\s*key|free\s*tier"
    r"|бесплат\w*|кредит\w*|промокод\w*|раздач\w*|бонус\w*|пробн\w*|триал\w*|ключ\w*)\b"
)
_URL = re.compile(r"https?://[^\s<>\"'()\[\]]+", re.IGNORECASE)
_TRAILING_PUNCT = ".,;:!?»\"'"

#: Суммы. Деньги — только с валютой рядом, иначе «100» в тексте стало бы суммой.
_MONEY_BEFORE = re.compile(r"(?<![\w.])(?:US\$|\$|USD)\s?(\d[\d,]*(?:\.\d{1,2})?)", re.IGNORECASE)
_MONEY_AFTER = re.compile(r"(?<![\w.])(\d[\d,]*(?:\.\d{1,2})?)\s?(?:\$|USD\b|долл\w*)", re.IGNORECASE)
_CREDITS = re.compile(r"(?<![\w.])(\d[\d,]*(?:\.\d{1,2})?)\s*([KkMmМмBb])?\s*(credits?|кредит\w*)", re.IGNORECASE)
_TOKENS = re.compile(r"(?<![\w.])(\d[\d,]*(?:\.\d{1,2})?)\s*([KkMmМмBb])?\s*(tokens?|токен\w*)", re.IGNORECASE)
_MULTIPLIER = {"k": Decimal(1000), "м": Decimal(1000), "m": Decimal(1_000_000), "b": Decimal(1_000_000_000)}

#: Период ищем только сразу за суммой: слово «monthly» в другом абзаце к ней не относится.
_PERIOD_AFTER = (
    (re.compile(r"(?i)^\s*(?:/|per\s+|в\s+|a\s+)(month|месяц\w*|monthly)"), "month"),
    (re.compile(r"(?i)^\s*(?:/|per\s+|в\s+|a\s+)(year|год\w*|yearly|annual\w*)"), "year"),
    (re.compile(r"(?i)^\s*(?:/|per\s+|в\s+|a\s+)(day|день|daily)"), "day"),
)

_KIND_HOSTING = re.compile(r"(?i)\b(?:hosting|vps|vds|server|хостинг\w*|сервер\w*)\b")
_KIND_PROXY = re.compile(r"(?i)\b(?:proxy|proxies|socks5?|прокси)\b")
_KIND_LLM = re.compile(r"(?i)\b(?:llm|gpt|claude|gemini|mistral|deepseek|api|токен\w*|tokens?|model|модел\w*)\b")

_UNKNOWN = "unknown"


class _Unavailable(Exception):
    """Источник недоступен (нет ключа, нет инструмента, отказ провайдера). Резерв решает вызывающий."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Candidate:
    """Кандидат в находку: только то, что реально написано в источнике."""

    service_id: str
    service_name: str
    canonical_url: str
    offer_kind: str
    description: str
    amounts: tuple[dict[str, Any], ...]
    source: str  # telegram | parallel | searxng
    source_ref: str  # remote_id поста или адрес результата поиска
    credentials_in_post: bool = False  # в тексте источника был ключ: значение вычищено, флаг остался

    @property
    def identity(self) -> str:
        """Ключ дедупликации внутри прохода — только сервис.

        `offer_kind` в ключ не входит намеренно: тип выводится из тех же слов текста и меняется от
        формулировки («free credits» → other, «free credits for tokens» → llm). Ключ идентичности
        `offer_identities` тип включает, поэтому два типа одного сервиса за один проход дали бы две
        карточки — ровно тот шум, ради устранения которого проход и появился. `plan_ref` и
        `campaign_ref` фоновому поиску взять неоткуда, они остаются пустыми.
        """
        return self.service_id


# ---- разбор текста ------------------------------------------------------------------------------------


def _clip(value: str, limit: int) -> str:
    """Обрезка по границе UTF-8: лимиты Wire считаются в байтах, а не в символах."""
    raw = value.encode("utf-8")
    if len(raw) <= limit:
        return value
    return raw[:limit].decode("utf-8", errors="ignore").rstrip()


def _collapse(value: str) -> str:
    return " ".join(value.split())


def _clean(value: str) -> tuple[str, bool]:
    """Текст без секретов; второй элемент — был ли секрет (тогда в карточке поднимается флаг)."""
    text_value, kinds = redact_text(value)
    return _collapse(text_value), bool(kinds)


def offer_urls(text_value: str) -> list[str]:
    """Ссылки, которые могут быть страницей оффера: http(s), без учётных данных, не соцсеть."""
    result: list[str] = []
    for raw in _URL.findall(text_value):
        url = raw.rstrip(_TRAILING_PUNCT)
        try:
            parts = urlsplit(url)
            parts.port  # noqa: B018 — нечисловой порт даёт ValueError
        except ValueError:
            continue
        host = (parts.hostname or "").lower().removeprefix("www.")
        if parts.scheme.lower() not in ("http", "https") or not host or parts.username or parts.password:
            continue
        if host in _NOT_OFFER_HOSTS or any(host.endswith("." + item) for item in _NOT_OFFER_HOSTS):
            continue
        if len(url) > 2048:
            continue
        if url not in result:
            result.append(url)
    return result


def looks_like_offer(text_value: str) -> bool:
    """Есть ли в тексте признак предложения. Адреса вырезаются: `/free` в ссылке — не обещание."""
    return _OFFER_WORDS.search(_URL.sub(" ", text_value)) is not None


def offer_kind_for(text_value: str) -> str:
    """Тип предложения по словам источника. Прокси и хостинг проверяются раньше LLM:
    «прокси для LLM» — это прокси, а не ключ к модели.

    Адреса вырезаются: `/api` в ссылке — это путь на сайте, а не обещание ключа к модели.
    """
    words = _URL.sub(" ", text_value)
    if _KIND_PROXY.search(words):
        return "proxy"
    if _KIND_HOSTING.search(words):
        return "hosting"
    if _KIND_LLM.search(words):
        return "llm"
    return "other"


def _decimal(raw: str, multiplier: Decimal | None) -> str | None:
    try:
        value = Decimal(raw.replace(",", ""))
    except (InvalidOperation, ValueError):
        return None
    if multiplier is not None:
        value *= multiplier
    if value <= 0 or value > Decimal("1000000000000"):
        return None
    formatted = format(value.normalize(), "f")
    return formatted


def _period_after(text_value: str, end: int) -> str:
    tail = text_value[end : end + 24]
    for pattern, period in _PERIOD_AFTER:
        if pattern.match(tail):
            return period
    return _UNKNOWN


def extract_amounts(text_value: str) -> tuple[dict[str, Any], ...]:
    """Суммы из текста. Деньги — только с валютой; кредиты и токены — со словом-единицей.

    Период берётся, лишь если он стоит сразу за суммой: «$50/month». Иначе `unknown`, потому что
    догадка о периоде — это уже выдуманные условия.
    """
    found: list[dict[str, Any]] = []
    #: Позиции цифр, уже объяснённых единицей («20» в «$20 credits»). Иначе одно и то же число
    #: попало бы дважды — как 20 долларов и как 20 кредитов, и сумма в карточке удвоилась бы.
    claimed: list[tuple[int, int]] = []

    def add(amount: str | None, unit: str, label: str | None, *, end: int, span: tuple[int, int]) -> None:
        if amount is None:
            return
        item: dict[str, Any] = {"amount": amount, "unit": unit, "period": _period_after(text_value, end)}
        if label is not None:
            item["unit_label"] = _clip(label, 512)
        key = (item["amount"], item["unit"], item["period"])
        if any((entry["amount"], entry["unit"], entry["period"]) == key for entry in found):
            return
        found.append(item)
        claimed.append(span)

    def taken(span: tuple[int, int]) -> bool:
        return any(start < span[1] and span[0] < end for start, end in claimed)

    # Единица с названием («20 credits», «1M tokens») точнее валютного знака: она объясняет, чего
    # именно 20, поэтому читается первой и занимает свои цифры.
    for pattern, unit in ((_CREDITS, "credits"), (_TOKENS, "tokens")):
        for match in pattern.finditer(text_value):
            suffix = (match.group(2) or "").lower()
            label = match.group(3).lower() if unit == "credits" else None
            add(
                _decimal(match.group(1), _MULTIPLIER.get(suffix)), unit, label,
                end=match.end(), span=match.span(1),
            )
    for pattern in (_MONEY_BEFORE, _MONEY_AFTER):
        for match in pattern.finditer(text_value):
            if taken(match.span(1)):
                continue
            add(_decimal(match.group(1), None), "usd", None, end=match.end(), span=match.span(1))
    return tuple(found[:16])


def service_name_for(service_id: str) -> str:
    """Читаемое имя из домена. Домен — факт источника, поэтому имя не выдумано, а выведено из него."""
    return _clip(service_id.replace("-", " ").replace(".", " ").title(), 512)


def candidate_from_text(
    text_value: str, *, url: str, source: str, source_ref: str
) -> Candidate | None:
    """Текст + адрес оффера → кандидат. Нет домена в адресе — кандидата нет."""
    try:
        host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return None
    service_id = normalize_service_id(host)
    if service_id is None:
        return None
    cleaned, redacted = _clean(text_value)
    if not cleaned:
        return None
    return Candidate(
        service_id=_clip(service_id, 128),
        service_name=service_name_for(service_id),
        canonical_url=_clip(url, 2048),
        offer_kind=offer_kind_for(cleaned),
        description=_clip(cleaned, 4096),
        amounts=extract_amounts(cleaned),
        source=source,
        source_ref=_clip(source_ref, 512),
        credentials_in_post=redacted,
    )


def candidate_from_post(body: str, *, source_id: str, remote_id: str) -> Candidate | None:
    """Пост Telegram → кандидат: нужен хотя бы один признак предложения и страница оффера."""
    if not body or len(body.strip()) < 12 or not looks_like_offer(body):
        return None
    urls = offer_urls(body)
    if not urls:
        return None
    return candidate_from_text(body, url=urls[0], source="telegram", source_ref=f"{source_id}:{remote_id}")


def candidate_from_result(title: str, url: str, snippet: str, *, source: str) -> Candidate | None:
    """Результат поиска → кандидат. Заголовок и выжимка — весь текст, который есть; больше не додумываем."""
    text_value = _collapse(" ".join(part for part in (title, snippet) if part))
    if not text_value or not looks_like_offer(text_value):
        return None
    return candidate_from_text(text_value, url=url, source=source, source_ref=url)


# ---- сведение кандидатов ------------------------------------------------------------------------------


def _richness(candidate: Candidate) -> tuple[int, int, str, str]:
    """Насколько кандидат полнее: больше сумм, длиннее описание, затем адрес и ссылка на источник.

    Последние два поля — не про полноту, а про детерминированность: при равной полноте выбор не
    должен зависеть от порядка, в котором источники ответили.
    """
    return (
        len(candidate.amounts),
        len(candidate.description),
        candidate.canonical_url,
        candidate.source_ref,
    )


def dedupe(candidates: Iterable[Candidate]) -> list[Candidate]:
    """Один кандидат на сервис: остаётся самый полный (см. `Candidate.identity`).

    Без этого прохода пост Telegram и результат Parallel про один сервис дали бы две ревизии
    с разными суммами, и `ingest_finding` создал бы две карточки (материальное изменение).
    """
    best: dict[str, Candidate] = {}
    for candidate in candidates:
        current = best.get(candidate.identity)
        if current is None or _richness(candidate) > _richness(current):
            best[candidate.identity] = candidate
    return list(best.values())


def draft_for(candidate: Candidate) -> dict[str, Any]:
    """Черновик для `findings.ingest_finding`. Проверка условий не выставляется: доказательств нет."""
    return {
        "terms": {
            "service_id": candidate.service_id,
            "service_name": candidate.service_name,
            "canonical_url": candidate.canonical_url,
            "offer_kind": candidate.offer_kind,
            "description": candidate.description,
            "amounts": [dict(item) for item in candidate.amounts],
        },
        "profile_ref": str(BACKGROUND_PROFILE_REF),
        "evidence_ids": [],
        "credentials_in_post": candidate.credentials_in_post,
        "is_referral": False,
    }


# ---- источник 1: посты Telegram -----------------------------------------------------------------------


def _cursor_value(row: TelegramMessage) -> str:
    return f"{row.observed_at.isoformat()}|{row.id}"


def _parse_cursor(value: str | None) -> tuple[datetime, uuid.UUID] | None:
    if not value:
        return None
    stamp, _, tail = value.partition("|")
    try:
        return datetime.fromisoformat(stamp), uuid.UUID(tail)
    except (ValueError, TypeError):
        return None  # испорченная отметка — читаем с начала; повтор ничего не дублирует (дедуп в ingest)


async def _watermark(session: AsyncSession) -> tuple[datetime, uuid.UUID] | None:
    await session.execute(
        pg_insert(SourceCursorRow)
        .values(source_ref=TELEGRAM_CURSOR_REF, source_type=TELEGRAM_CURSOR_TYPE)
        .on_conflict_do_nothing()
    )
    row = await session.scalar(
        select(SourceCursorRow)
        .where(SourceCursorRow.source_ref == TELEGRAM_CURSOR_REF)
        .execution_options(populate_existing=True)
    )
    return None if row is None else _parse_cursor(row.cursor)


async def _advance_watermark(session: AsyncSession, value: str) -> None:
    """Сдвинуть отметку вперёд. Назад — нельзя: два прохода сразу (или сброс после сбоя) не должны
    вернуть её к началу и перечитать уже принятые посты."""
    row = await session.scalar(
        select(SourceCursorRow)
        .where(SourceCursorRow.source_ref == TELEGRAM_CURSOR_REF)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        return
    current = _parse_cursor(row.cursor)
    incoming = _parse_cursor(value)
    if incoming is not None and (current is None or incoming > current):
        row.cursor = value
        row.revision += 1
        await session.flush()


async def telegram_batch(
    session: AsyncSession, *, now: datetime, limit: int = MESSAGE_LIMIT
) -> tuple[list[Candidate], str | None, int]:
    """Посты после отметки: кандидаты, новая отметка и сколько постов просмотрено.

    Отметка не двигается здесь — вызывающий сдвигает её после того, как кандидаты приняты.
    Иначе сбой приёма потерял бы посты: они уже «обработаны», а находок по ним нет.
    """
    watermark = await _watermark(session)
    query = select(TelegramMessage).order_by(TelegramMessage.observed_at, TelegramMessage.id).limit(limit)
    if watermark is not None:
        stamp, message_id = watermark
        query = query.where(
            or_(
                TelegramMessage.observed_at > stamp,
                and_(TelegramMessage.observed_at == stamp, TelegramMessage.id > message_id),
            )
        )
    rows = list(await session.scalars(query))
    fresh_after = now - MAX_POST_AGE
    candidates = [
        candidate
        for row in rows
        if (row.published_at or row.observed_at) >= fresh_after
        and (candidate := candidate_from_post(row.body, source_id=str(row.source_id), remote_id=row.remote_id)) is not None
    ]
    return candidates, (None if not rows else _cursor_value(rows[-1])), len(rows)


# ---- источник 2: Parallel Search ----------------------------------------------------------------------


def load_master_keys(env: Mapping[str, str] | None = None) -> CryptoKeyRing | None:
    """Ключ шифрования секретов из файла окружения службы. Нет файла или он не 32 байта/0600 — `None`.

    Версия ключа в наборе — 1: столько записано в `credentials.key_version` у добытых ключей.
    После ротации владельцем старый секрет не расшифруется, и Parallel честно станет недоступен
    (резерв — SearXNG), а не «тихо ничего не найдёт».
    """
    values = os.environ if env is None else env
    path = values.get("SWARMDECK_MASTER_KEY_FILE", "").strip()
    if not path:
        return None
    try:
        return CryptoKeyRing({1: read_external_key(path)}, 1)
    except CryptoConfigurationError:
        log.warning("ключ шифрования недоступен: Parallel Search не используется")
        return None


class ParallelSource:
    """Один запрос Parallel Search как платный вызов: допуск → резерв → ключ → отправка → расчёт.

    Порядок шагов повторяет `tool_calls.run` (и `claim_captcha.solve`): сеть никогда не идёт под
    блокировкой, а исход после отправки не остаётся без учёта. Ключ берётся только через
    `credentials.read_secret_for_tool` — журнал доступа пишется, значение наружу не выходит.
    """

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        keys: CryptoKeyRing | None = None,
        resolver: Any = None,
        transport: Any = None,
    ) -> None:
        self._sm = sessionmaker
        self._keys = keys if keys is not None else load_master_keys()
        self._resolver = resolver or SystemResolver()
        self._transport = transport

    async def _tool(self, session: AsyncSession) -> tool_registry.ToolDef:
        """Включённый инструмент с адаптером `parallel_search` (имя в реестре — дело владельца)."""
        tool_id = await session.scalar(
            text("SELECT tool_id FROM tool_defs WHERE adapter = 'parallel_search' AND enabled ORDER BY name LIMIT 1")
        )
        if tool_id is None:
            raise _Unavailable("parallel_not_configured")
        tool = await tool_registry.get_tool(session, tool_id)
        if tool.credential_id is None:
            raise _Unavailable("parallel_no_credential")
        if tool.price_per_call_usd is None:
            raise _Unavailable("parallel_price_unknown")
        return tool

    async def search(self, query: str, *, limit: int, run_key: str) -> list[Candidate]:
        if self._keys is None:
            raise _Unavailable("no_master_key")
        data = ta.ToolInput(query, limit=max(1, min(limit, ta.MAX_ITEMS)))
        arguments_hash = "sha256:" + hashlib.sha256(
            json.dumps(["parallel", query, data.limit], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        async with transaction(self._sm) as session:
            tool = await self._tool(session)
            adapter = ta.ADAPTERS[tool.adapter]
            price = tool.price_per_call_usd
            admission = await paid_calls.admit(
                session,
                kind=OperationKind.tool_call,
                safety=OperationSafety.nonrepeatable,
                logical_action_key=f"{WORKFLOW_SCOPE}:{run_key}:{arguments_hash[:32]}",
                arguments_hash=arguments_hash,
                upper_bound_usd=tool_registry.money_str(price * adapter.reserve_units(data)),
                source_revision=tool.revision,
                price_revision=tool.revision,
                workflow_scope=WORKFLOW_SCOPE,
                scopes=(BudgetScope.consumables,),
                paid=True,
                price_known=True,
            )
            if not admission.created and admission.attempt.state != "prepared":
                # тот же вызов уже был в этом слоте: платный запрос слепо не повторяем (B30)
                raise _Unavailable("parallel_already_called")
            attempt_id, operation = admission.attempt.attempt_id, admission.operation
            base_url, auth_scheme, tool_name = tool.base_url, tool.auth_scheme, tool.name

        def usage(*, outcome: str, sent: str, cost: Decimal | None) -> Any:
            return paid_calls.usage_draft(
                operation_id=operation.operation_id,
                service=f"tool:{tool_name}",
                kind="other",
                purpose="system",
                outcome=outcome,
                sent=sent,
                paid=True,
                cost_usd=None if cost is None else str(cost),
                cost_basis="tariff_calculated" if cost is not None else "unknown",
            )

        try:
            pinned = await ta.pin_tool(base_url, adapter, self._resolver)
            async with transaction(self._sm) as session:
                value = await credentials.read_secret_for_tool(
                    session, tool.credential_id, keys=self._keys, actor_id=ACTOR, purpose=CredentialPurpose.system
                )
                secret = value.reveal_bytes().decode("utf-8")
                value.clear()
                await paid_calls.dispatch(
                    session, attempt_id, expected_revision=operation.revision, paid=True, price_known=True
                )
        except _Unavailable:
            raise
        except SwarmError:
            raise
        except Exception as exc:  # noqa: BLE001 — DNS/SSRF/ключ: ничего не отправлено
            # Допуск уже выдан и резерв взят: без освобождения он висел бы до ручной сверки.
            # Исход — «не отправлено», поэтому резерв снимается полностью, а не помечается неизвестным.
            try:
                async with transaction(self._sm) as session:
                    await paid_calls.abandon_unsent(
                        session, attempt_id, evidence_id=uuid.uuid4(),
                        usage=usage(outcome="error", sent="no", cost=None), event_key=f"final:{attempt_id}",
                    )
            except Exception:  # noqa: BLE001 — не вышло освободить: резерв остаётся до сверки
                log.warning("резерв вызова Parallel не освобождён")
            raise _Unavailable(f"parallel_setup_{type(exc).__name__}") from None

        try:
            items, units = await ta.execute_priced(
                adapter, base_url=base_url, auth_scheme=auth_scheme, secret=secret, data=data, pinned=pinned,
                transport=self._transport,
            )
        except ta.ProviderRejected as exc:
            async with transaction(self._sm) as session:
                await paid_calls.settle_error(
                    session, attempt_id, evidence_id=uuid.uuid4(),
                    usage=usage(outcome="error", sent="yes", cost=None), event_key=f"final:{attempt_id}",
                )
            raise _Unavailable(f"parallel_rejected_{exc.reason}") from None
        except ta.OutcomeUnknown as exc:
            async with transaction(self._sm) as session:
                await paid_calls.settle_unknown(
                    session, attempt_id, reason=f"parallel_{exc.reason}",
                    usage=usage(outcome="unknown", sent="unknown", cost=None), event_key=f"final:{attempt_id}",
                )
            raise _Unavailable(f"parallel_unknown_{exc.reason}") from None
        except BaseException:  # отмена и прочее: исход неизвестен, резерв не освобождаем таймером
            async with transaction(self._sm) as session:
                await paid_calls.settle_unknown(
                    session, attempt_id, reason="parallel_interrupted",
                    usage=usage(outcome="unknown", sent="unknown", cost=None), event_key=f"final:{attempt_id}",
                )
            raise
        finally:
            secret = ""

        async with transaction(self._sm) as session:
            await paid_calls.settle_success(
                session, attempt_id, usage=usage(outcome="success", sent="yes", cost=price * units),
                event_key=f"final:{attempt_id}",
            )
        return [
            candidate
            for item in items
            if (candidate := candidate_from_result(item.title, item.url, item.snippet, source="parallel")) is not None
        ]


# ---- источник 3: SearXNG (резерв) ---------------------------------------------------------------------


async def searxng_candidates(
    provider: Any, queries: Sequence[str], *, limit: int
) -> list[Candidate]:
    """Резервный источник: тот же разбор, что у Parallel. Ошибка одного запроса не отменяет остальные."""
    result: list[Candidate] = []
    for query in queries:
        try:
            items = await provider.search(query, language=None, limit=limit)
        except Exception as exc:  # noqa: BLE001 — поисковик владельца может быть выключен: это не сбой джобы
            log.warning("резервный поиск не ответил (%s)", type(exc).__name__)
            continue
        for item in items:
            candidate = candidate_from_result(
                getattr(item, "title", ""), getattr(item, "url", ""), getattr(item, "snippet", ""), source="searxng"
            )
            if candidate is not None:
                result.append(candidate)
    return result


def _searxng_from_env(env: Mapping[str, str] | None = None) -> SearxngSearch | None:
    values = os.environ if env is None else env
    url = values.get("SWARMDECK_SEARCH_URL", "").strip()
    if not url:
        return None
    try:
        return SearxngSearch(url)
    except ValueError:
        return None


# ---- один проход --------------------------------------------------------------------------------------


async def sweep(
    sessionmaker: async_sessionmaker[AsyncSession],
    owner_id: uuid.UUID | str,
    *,
    now: datetime | None = None,
    parallel: Any = None,
    searxng: Any = None,
    keys: CryptoKeyRing | None = None,
    message_limit: int = MESSAGE_LIMIT,
    candidate_limit: int = CANDIDATE_LIMIT,
    queries: Sequence[str] = PARALLEL_QUERIES,
    results_per_query: int = RESULTS_PER_QUERY,
) -> dict[str, Any]:
    """Один проход поиска: собрать кандидатов из всех доступных источников и принять их как находки.

    `parallel`/`searxng`: `None` — собрать обычным способом, объект — использовать его (тесты),
    `False` — источник выключен. Возвращает статистику; исключение одного источника не роняет проход.
    """
    owner = uuid.UUID(str(owner_id))
    moment = now or datetime.now(UTC)
    run_key = moment.strftime("%Y%m%dT%H%M%SZ")
    stats: dict[str, Any] = {
        "telegram": 0, "parallel": 0, "searxng": 0, "candidates": 0,
        "created": 0, "duplicates": 0, "uncertain": 0, "rejected": 0, "failed": 0,
        "scanned": 0, "sources": [],
    }

    # 1. Посты Telegram: чтение и разбор — в одной транзакции, но без сети и без приёма находок.
    async with transaction(sessionmaker) as session:
        posts, watermark, stats["scanned"] = await telegram_batch(session, now=moment, limit=message_limit)
    stats["telegram"] = len(posts)
    if posts:
        stats["sources"].append("telegram")

    # 2. Parallel Search: сеть вне транзакции.
    found: list[Candidate] = list(posts)
    parallel_ok = False
    if parallel is not False and queries:
        source = parallel if parallel is not None else ParallelSource(sessionmaker, keys=keys)
        for query in queries:
            try:
                items = await source.search(query, limit=results_per_query, run_key=run_key)
            except _Unavailable as exc:
                stats["failed"] += 1
                log.info("Parallel недоступен (%s): используется резерв", exc.reason)
                continue
            except Exception as exc:  # noqa: BLE001 — сбой одного запроса не отменяет остальные источники
                stats["failed"] += 1
                log.warning("Parallel: запрос не выполнен (%s)", type(exc).__name__)
                continue
            parallel_ok = True
            stats["parallel"] += len(items)
            found.extend(items)
        if stats["parallel"]:
            stats["sources"].append("parallel")

    # 3. Резерв — только если Parallel не дал ни одного успешного ответа.
    if not parallel_ok and searxng is not False:
        provider = searxng if searxng is not None else _searxng_from_env()
        if provider is not None:
            try:
                # Резерв идёт дважды: общие запросы и отдельный проход по .ai-доменам,
                # где сидят ИИ-стартапы с free tier и которых нет в общих подборках.
                items = await searxng_candidates(provider, tuple(queries) + AI_QUERIES, limit=results_per_query)
            except Exception as exc:  # noqa: BLE001 — резерв тоже может быть недоступен
                stats["failed"] += 1
                log.warning("резервный поиск не выполнен (%s)", type(exc).__name__)
                items = []
            stats["searxng"] = len(items)
            found.extend(items)
            if items:
                stats["sources"].append("searxng")
            if isinstance(provider, SearxngSearch):
                await provider.aclose()

    # 4. Приём: один кандидат на сервис, каждый — в своей точке сохранения.
    chosen = dedupe(found)[:candidate_limit]
    stats["candidates"] = len(chosen)
    evidence_scope = uuid.uuid5(EVIDENCE_SCOPE_NAMESPACE, str(owner))
    async with transaction(sessionmaker) as session:
        for candidate in chosen:
            try:
                async with session.begin_nested():
                    result = await findings.ingest_finding(
                        session, owner_id=owner, task_id=evidence_scope, draft=draft_for(candidate),
                    )
            except GuardViolation:
                stats["rejected"] += 1  # ключ в тексте: черновик с секретом не принимается
                continue
            except SwarmError as exc:
                stats["rejected"] += 1
                log.info("кандидат %s отклонён: %s", candidate.service_id, exc.code.value)
                continue
            if result.kind is IngestKind.created:
                stats["created"] += 1
            elif result.kind is IngestKind.uncertain:
                stats["uncertain"] += 1
            else:  # enriched / unchanged / suppressed — карточка уже была
                stats["duplicates"] += 1
        if watermark is not None:
            await _advance_watermark(session, watermark)
    return stats


def format_stats(stats: Mapping[str, Any]) -> str:
    """Строка для журнала job'а: видно, откуда пришли кандидаты и что с ними стало."""
    parts = [
        f"постов: {stats.get('scanned', 0)}",
        f"кандидатов: {stats.get('candidates', 0)}",
        f"создано: {stats.get('created', 0)}",
        f"дублей: {stats.get('duplicates', 0)}",
        f"неуверенных: {stats.get('uncertain', 0)}",
        f"отклонено: {stats.get('rejected', 0)}",
        f"источники: {', '.join(stats.get('sources') or []) or 'нет'}",
    ]
    if stats.get("failed"):
        parts.append(f"сбоев источников: {stats['failed']}")
    return ", ".join(parts)
