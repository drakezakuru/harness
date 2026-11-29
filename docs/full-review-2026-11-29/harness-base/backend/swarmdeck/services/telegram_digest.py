"""Выжимка собранных постов ТГ-каналов для агента-искателя.

Канон 2026-10-15: посты про карты, абузы, мультиаккаунты, рефералки и обходы собираются и идут
в работу (группа C снята); фильтр отбрасывает только «не по теме». Остальной текст проходит
редактор секретов. Агент получает ссылки и краткий текст, а не сырой поток."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable

from dontdo.guards.digest import post_reason
from dontdo.guards.secrets import redact_text

_URL = re.compile(r"https?://[^\s)>\]]+")


_COUNTERS = ("seen", "dropped_card", "dropped_abuse", "off_topic", "duplicate", "kept")


def build_digest(
    posts: Iterable[tuple[str, str]], *, max_chars: int = 12000, per_post: int = 280, channels: dict[str, dict[str, int]] | None = None
) -> tuple[str, dict]:
    """`posts` — пары (канал, текст). Возвращает (текст выжимки, счётчики).

    Если передан словарь `channels`, в нём те же счётчики накапливаются по каждому каналу (форма `stats` не меняется)."""
    seen: set[str] = set()
    lines: list[str] = []
    stats = dict.fromkeys(_COUNTERS, 0)

    def bump(channel: str, key: str) -> None:
        stats[key] += 1
        if channels is not None:
            channels.setdefault(channel, dict.fromkeys(_COUNTERS, 0))[key] += 1

    used = 0
    for channel, body in posts:
        bump(channel, "seen")
        reason = post_reason(body)
        if reason is not None:
            bump(channel, reason)
            continue
        key = hashlib.sha256(" ".join(body.lower().split()).encode()).hexdigest()
        if key in seen:
            bump(channel, "duplicate")
            continue
        seen.add(key)
        safe, _ = redact_text(body)
        links = list(dict.fromkeys(_URL.findall(safe)))[:4]
        text = " ".join(_URL.sub("", safe).split())[:per_post]
        line = f"- [{channel}] {text}" + (f" | ссылки: {' '.join(links)}" if links else "")
        if used + len(line) > max_chars:
            break
        lines.append(line)
        used += len(line) + 1
        bump(channel, "kept")
    return "\n".join(lines), stats


def channel_report(channels: dict[str, dict[str, int]]) -> list[dict]:
    """Доля отброшенного фильтром (не по теме) от прочитанного по каждому каналу; дубли считаются отдельно.
    Сначала каналы, где фильтр отбрасывает больше всего: так видно, какие каналы читаются зря."""
    report = []
    for channel, counts in channels.items():
        dropped = counts["dropped_card"] + counts["dropped_abuse"] + counts["off_topic"]
        share = round(dropped / counts["seen"], 2) if counts["seen"] else 0.0
        report.append({"channel": channel, **counts, "filtered": dropped, "filtered_share": share})
    return sorted(report, key=lambda item: (-item["filtered_share"], -item["seen"], item["channel"]))


GOAL_TEMPLATE = (
    "Ниже выжимка свежих постов публичных ТГ-каналов про бесплатные API, кредиты и промо. Для каждого пункта проверь по официальному "
    "источнику (сайт провайдера, документация), что оффер реален и действует сейчас. Карта, телефон, KYC и капча — рабочие детали "
    "получения, а не повод пропустить оффер: claim автоматический (канон 2026-10-15), барьеры решаются штатными инструментами. "
    "В отчёте: провайдер, что даётся, условия, ссылка на официальный источник, что именно проверено.\n\n"
    "Выжимка:\n"
)
