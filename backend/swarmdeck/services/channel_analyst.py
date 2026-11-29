"""Аналитик канала (channel-analyst; РОЛИ-2026-10-17, домен «Контент»): статистика @antivibedrake → contenter'у.

Читает `telegram_messages` зарегистрированного источника-канала (метрики views/forwards/replies/reactions
собирает `telegram_ingestion`; таблицы общие — новых миграций не нужно) и готовит ведомость «что заходит»:
медианы просмотров и вовлечения по срезам (медиа, длина, час публикации, ссылки), топ-посты, рекомендации.

Механика — кодом, без модели и без сети (ПД-1): роль channel-analyst получает текст ведомости и разворачивает
рекомендации для contenter'а. Выводы только из данных: мало наблюдений — рекомендации нет, а не домысел (B40).
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from swarmdeck.core.models.telegram import TelegramMessage, TelegramRegistry
from swarmdeck.wire.errors import ErrorCode, SwarmError

DAYS_DEFAULT = 30
POSTS_LIMIT = 500
MIN_BUCKET = 3  # меньше наблюдений в срезе — вывод не делаем
LIFT_STRONG = 1.5  # срез выше медианы канала в 1.5+ раза — «заходит»
LIFT_WEAK = 0.67  # ниже в 0.67 раза — «проседает»
_LINK_RE = re.compile(r"https?://", re.IGNORECASE)

MEDIA_NAMES = {"text": "текст", "photo": "фото", "document": "документ", "poll": "опрос", "webpage": "ссылка-превью"}
HOUR_BANDS = {"night": (0, 6), "morning": (6, 12), "day": (12, 18), "evening": (18, 24)}
HOUR_BAND_NAMES = {"night": "ночь (0–6)", "morning": "утро (6–12)", "day": "день (12–18)", "evening": "вечер (18–24)"}
LENGTH_BANDS = {"short": (0, 300), "mid": (300, 900), "long": (900, 10**9)}
LENGTH_NAMES = {"short": "короткие (<300)", "mid": "средние (300–900)", "long": "длинные (900+)"}


@dataclass(frozen=True)
class PostStat:
    """Один пост канала: метрики из telegram_ingestion + производные (длина, час, наличие ссылки)."""

    remote_id: str
    published_at: datetime | None
    views: int | None
    forwards: int
    replies: int
    reactions: int
    media: str
    length: int
    has_link: bool

    @property
    def hour(self) -> int | None:
        return self.published_at.hour if self.published_at else None

    @property
    def engagement(self) -> float | None:
        """(реакции + репосты + ответы) / просмотры; без просмотров вовлечение не считается."""
        if not self.views:
            return None
        return (self.reactions + self.forwards + self.replies) / self.views


@dataclass(frozen=True)
class BucketStat:
    n: int
    median_views: int | None
    median_engagement: float | None


@dataclass(frozen=True)
class Summary:
    posts_total: int
    posts_with_views: int
    median_views: int | None
    median_engagement: float | None
    by_media: dict[str, BucketStat] = field(default_factory=dict)
    by_length: dict[str, BucketStat] = field(default_factory=dict)
    by_hour: dict[str, BucketStat] = field(default_factory=dict)
    by_link: dict[str, BucketStat] = field(default_factory=dict)  # "link" / "no_link"
    top_posts: tuple[PostStat, ...] = field(default_factory=tuple)


def median(values: list[float]) -> float | None:
    """Медиана; пустой список → None (вывод «нет данных», а не 0)."""
    ordered = sorted(values)
    n = len(ordered)
    if n == 0:
        return None
    mid = n // 2
    return ordered[mid] if n % 2 else (ordered[mid - 1] + ordered[mid]) / 2


def from_row(msg: TelegramMessage) -> PostStat:
    metrics = msg.metrics or {}
    return PostStat(
        remote_id=str(msg.remote_id),
        published_at=msg.published_at,
        views=metrics.get("views"),
        forwards=metrics.get("forwards") or 0,
        replies=metrics.get("replies") or 0,
        reactions=metrics.get("reactions") or 0,
        media=str(metrics.get("media") or "text"),
        length=len(msg.body or ""),
        has_link=bool(_LINK_RE.search(msg.body or "")),
    )


def _bucket(posts: list[PostStat]) -> BucketStat:
    return BucketStat(
        n=len(posts),
        median_views=_int_or_none(median([float(p.views) for p in posts if p.views is not None])),
        median_engagement=median([p.engagement for p in posts if p.engagement is not None]),
    )


def _int_or_none(value: float | None) -> int | None:
    return None if value is None else int(value)


def length_band(length: int) -> str:
    for name, (low, high) in LENGTH_BANDS.items():
        if low <= length < high:
            return name
    return "long"


def hour_band(hour: int) -> str:
    for name, (low, high) in HOUR_BANDS.items():
        if low <= hour < high:
            return name
    return "day"


def summarize(posts: list[PostStat]) -> Summary:
    """Срезы по медиа/длине/часу/ссылке: медианы просмотров и вовлечения; топ-5 по вовлечению."""
    views = [p.views for p in posts if p.views is not None]
    engagements = [p.engagement for p in posts if p.engagement is not None]

    def group(key) -> dict[str, BucketStat]:
        groups: dict[str, list[PostStat]] = {}
        for post in posts:
            name = key(post)
            if name is not None:
                groups.setdefault(name, []).append(post)
        return {name: _bucket(items) for name, items in sorted(groups.items())}

    top = sorted(
        (p for p in posts if p.engagement is not None and (p.views or 0) >= 10),
        key=lambda p: p.engagement or 0,
        reverse=True,
    )[:5]
    return Summary(
        posts_total=len(posts),
        posts_with_views=len(views),
        median_views=_int_or_none(median([float(v) for v in views])),
        median_engagement=median(engagements),
        by_media=group(lambda p: p.media),
        by_length=group(lambda p: length_band(p.length)),
        by_hour=group(lambda p: hour_band(p.hour) if p.hour is not None else None),
        by_link=group(lambda p: "link" if p.has_link else "no_link"),
        top_posts=tuple(top),
    )


def _fmt_pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def _slice_recommendations(
    title: str,
    names: dict[str, str],
    buckets: dict[str, BucketStat],
    overall: float,
) -> list[str]:
    recs: list[str] = []
    for name, stat in buckets.items():
        if stat.n < MIN_BUCKET or stat.median_engagement is None:
            continue
        lift = stat.median_engagement / overall
        label = names.get(name, name)
        if lift >= LIFT_STRONG:
            recs.append(
                f"{title}: «{label}» заходят — вовлечение {_fmt_pct(stat.median_engagement)} "
                f"против {_fmt_pct(overall)} в среднем (×{lift:.1f}, постов: {stat.n}). Делай больше таких."
            )
        elif lift <= LIFT_WEAK:
            recs.append(
                f"{title}: «{label}» проседают — вовлечение {_fmt_pct(stat.median_engagement)} "
                f"против {_fmt_pct(overall)} (×{lift:.2f}, постов: {stat.n}). Разберись или режь долю."
            )
    return recs


def recommendations(summary: Summary) -> list[str]:
    """Обратная связь contenter'у: только срезы с достаточной выборкой и заметным отличием от медианы канала."""
    overall = summary.median_engagement
    if overall is None or overall <= 0:
        return ["Вовлечение пока не считается (нет просмотров/реакций в выборке) — собери статистику читателем канала."]
    recs: list[str] = []
    recs += _slice_recommendations("Медиа", MEDIA_NAMES, summary.by_media, overall)
    recs += _slice_recommendations("Длина", LENGTH_NAMES, summary.by_length, overall)
    recs += _slice_recommendations("Час публикации (UTC)", HOUR_BAND_NAMES, summary.by_hour, overall)
    recs += _slice_recommendations(
        "Ссылки", {"link": "со ссылкой", "no_link": "без ссылки"}, summary.by_link, overall
    )
    if not recs:
        recs.append("Срезы без заметных отличий от медианы канала — текущий микс форматов работает ровно.")
    return recs


def format_report(channel: str, days: int, summary: Summary, recs: list[str]) -> str:
    """Ведомость единого формата: период / что проверено / находки / рекомендации contenter'у."""
    lines = [
        f"Аналитика канала {channel} · {days} дн.",
        "",
        f"Проверено: постов {summary.posts_total}, с просмотрами {summary.posts_with_views}; "
        f"медиана просмотров {summary.median_views if summary.median_views is not None else 'нет данных'}, "
        f"медиана вовлечения {_fmt_pct(summary.median_engagement) if summary.median_engagement is not None else 'нет данных'}.",
    ]
    if summary.top_posts:
        lines.append("")
        lines.append("Топ по вовлечению:")
        for post in summary.top_posts:
            when = post.published_at.date().isoformat() if post.published_at else "без даты"
            views = post.views if post.views is not None else "?"
            lines.append(
                f"- #{post.remote_id} ({when}, {post.media}, {post.length} зн.): "
                f"просмотры {views}, вовлечение {_fmt_pct(post.engagement or 0)}"
            )
    lines.append("")
    lines.append("Рекомендации contenter'у:")
    lines += [f"- {rec}" for rec in recs]
    return "\n".join(lines)


# ---- Чтение из БД --------------------------------------------------------------------------------------------


def _norm_handle(value: str) -> str:
    handle = value.strip().lower().lstrip("@")
    if not handle or len(handle) > 100:
        raise SwarmError(ErrorCode.validation_error)
    return handle


async def _resolve_source(session, owner_id, *, handle: str | None, source_id: uuid.UUID | str | None):
    """Канал = telegram_registry kind='source' владельца; поиск по id или по label без «@» и регистра."""
    query = select(TelegramRegistry).where(
        TelegramRegistry.owner_id == owner_id, TelegramRegistry.kind == "source"
    )
    if source_id is not None:
        try:
            sid = source_id if isinstance(source_id, uuid.UUID) else uuid.UUID(str(source_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise SwarmError(ErrorCode.validation_error) from exc
        query = query.where(TelegramRegistry.id == sid)
    elif handle:
        query = query.where(
            func.lower(func.ltrim(TelegramRegistry.label, "@")) == _norm_handle(handle)
        )
    else:
        raise SwarmError(ErrorCode.validation_error)
    source = await session.scalar(query)
    if source is None:
        raise SwarmError(ErrorCode.not_found)
    return source


async def load_posts(
    session,
    owner_id,
    *,
    handle: str | None = None,
    source_id: uuid.UUID | str | None = None,
    days: int = DAYS_DEFAULT,
    limit: int = POSTS_LIMIT,
) -> list[PostStat]:
    """Посты канала за период (по published_at, иначе по observed_at), свежие первыми."""
    source = await _resolve_source(session, owner_id, handle=handle, source_id=source_id)
    days = min(max(int(days), 1), 365)
    since = datetime.now(UTC) - timedelta(days=days)
    when = func.coalesce(TelegramMessage.published_at, TelegramMessage.observed_at)
    rows = await session.scalars(
        select(TelegramMessage)
        .where(TelegramMessage.source_id == source.id, when >= since)
        .order_by(when.desc())
        .limit(min(max(int(limit), 1), 5000))
    )
    return [from_row(msg) for msg in rows]


async def build_report(
    session,
    owner_id,
    *,
    handle: str | None = None,
    source_id: uuid.UUID | str | None = None,
    days: int = DAYS_DEFAULT,
) -> dict[str, Any]:
    """Вся цепочка: источник → посты → срезы → рекомендации → текст ведомости для contenter'а."""
    source = await _resolve_source(session, owner_id, handle=handle, source_id=source_id)
    posts_found = await load_posts(session, owner_id, source_id=source.id, days=days)
    summary = summarize(posts_found)
    recs = recommendations(summary)
    label = source.label if source.label.startswith("@") else f"@{source.label}"
    if not posts_found:
        recs = ["За период постов не найдено — проверь, что читатель канала включён и обходит источник."]
    return {
        "channel": label,
        "days": days,
        "summary": summary,
        "recommendations": recs,
        "text": format_report(label, days, summary, recs),
    }
