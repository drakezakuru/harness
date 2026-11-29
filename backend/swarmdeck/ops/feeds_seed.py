"""Заполнение реестра источников информации: `python -m swarmdeck.ops.feeds_seed [--apply]` (без флага — предпросмотр).

Идемпотентно: связывает уже заведённые Telegram-каналы и разделы lolz с реестром и добавляет примеры (все выключены,
в сеть команда не ходит). Секреты не трогаются."""

from __future__ import annotations

import argparse
import asyncio

from sqlalchemy import select

from swarmdeck.core.db import make_engine, make_sessionmaker, transaction
from swarmdeck.core.models.feeds import InfoFeed
from swarmdeck.core.models.telegram import TelegramRegistry
from swarmdeck.services import feeds
from swarmdeck.wire.c19_feeds import FeedPlatform

LOLZ_SECTIONS = ((9, "lolz: Халява"), (897, "lolz: Промокоды"))
# (платформа, адрес, название, язык, страна, размер, теги); все выключены — владелец включает сам
EXAMPLES = (
    ("rss", "https://www.v2ex.com/index.xml", "V2EX (китайское IT-сообщество)", "zh", "CN", "large", ["it", "zh"]),
    ("rss", "https://sspai.com/feed", "少数派 (sspai)", "zh", "CN", "medium", ["софт", "zh"]),
    ("reddit", "r/FreeGameFindings", "Reddit: FreeGameFindings", "en", None, "large", ["игры", "халява"]),
    ("rss", "https://hnrss.org/newest?q=free+tier", "Hacker News: free tier", "en", None, "large", ["бесплатные тарифы"]),
    ("rss", "https://habr.com/ru/rss/news/?fl=ru", "Хабр: новости", "ru", "RU", "large", ["it"]),
    ("rss", "https://www.opennet.ru/opennews/opennews_all.rss", "OpenNet: новости", "ru", "RU", "medium", ["opensource"]),
)


async def seed(sm, *, apply: bool = True) -> dict:
    created: list[str] = []
    async with transaction(sm) as session:
        have = {(r.platform, r.url_or_handle) for r in await session.scalars(select(InfoFeed))}
        planned: list[dict] = []
        channels = await session.scalars(
            select(TelegramRegistry).where(TelegramRegistry.kind == "source", TelegramRegistry.remote_id.is_not(None))
        )
        for reg in channels:
            planned.append(
                {"platform": "telegram", "url_or_handle": reg.remote_id, "title": reg.label, "enabled": reg.enabled,
                 "link": {"telegram_registry_id": reg.id}}
            )
        for forum_id, title in LOLZ_SECTIONS:
            planned.append(
                {"platform": "lolz", "url_or_handle": f"lolz:{forum_id}", "title": title, "language": "ru", "size_class": "large",
                 "link": {"lolz_source_ref": f"lolz:{forum_id}"}}
            )
        for platform, handle, title, language, country, size, tags in EXAMPLES:
            planned.append(
                {"platform": platform, "url_or_handle": handle, "title": title, "language": language, "country": country,
                 "size_class": size, "tags": tags}
            )
        for item in planned:
            link = item.pop("link", {})
            canon = feeds.canonical_handle(FeedPlatform(item["platform"]), item["url_or_handle"])
            if (item["platform"], canon) in have:
                continue
            have.add((item["platform"], canon))
            created.append(f"{item['platform']}:{canon}")
            if apply:
                await feeds.create_feed(session, item, **link)
    return {"applied": apply, "created" if apply else "missing": created}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Реестр источников информации (по умолчанию — предпросмотр)")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    from swarmdeck.config import load_settings

    settings = load_settings()

    async def run() -> dict:
        engine = make_engine(settings.database_url)
        try:
            return await seed(make_sessionmaker(engine), apply=args.apply)
        finally:
            await engine.dispose()

    print(asyncio.run(run()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
