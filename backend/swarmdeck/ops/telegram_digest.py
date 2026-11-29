"""Выжимка постов ТГ-каналов и тем форума lolz: `python -m swarmdeck.ops.telegram_digest [--limit N] [--create-task] [--with-forum]`.

Без флага печатает выжимку и счётчики. С `--create-task` ставит задачу роли `finder` с выжимкой в цели. После счётчиков печатается доля отброшенного фильтром по каждому каналу.
С `--with-forum` в ту же выжимку добавляются темы форума lolz."""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime, timedelta

from sqlalchemy import func, select

from swarmdeck.core.db import make_engine, make_sessionmaker, transaction
from swarmdeck.core.models.lolz import LolzThread
from swarmdeck.core.models.telegram import TelegramMessage, TelegramRegistry
from swarmdeck.services import tasks
from swarmdeck.services.telegram_digest import GOAL_TEMPLATE, build_digest, channel_report


async def run(sm, owner_id, *, limit: int, create: bool, since_hours: float | None = None, with_forum: bool = False) -> dict:
    async with transaction(sm) as session:
        query = (
            select(TelegramMessage.observed_at, TelegramRegistry.label, TelegramMessage.body)
            .join(TelegramRegistry, TelegramRegistry.id == TelegramMessage.source_id)
            .where(TelegramRegistry.owner_id == owner_id, TelegramRegistry.enabled.is_(True))
        )
        if since_hours is not None:
            query = query.where(TelegramMessage.observed_at >= func.now() - timedelta(hours=since_hours))
        rows = (await session.execute(
            query
            .order_by(TelegramMessage.observed_at.desc(), TelegramMessage.remote_id.desc())
            .limit(limit)
        )).all()
        # Общий список с временем: каналы и форум идут вперемешку по свежести, а не «форум в конце»
        # (иначе лимит символов выжимки выбирают каналы и темы форума в неё не попадают).
        dated: list[tuple[datetime, str, str]] = [(seen, label, body) for seen, label, body in rows]
        if with_forum:
            forum = (
                await session.execute(
                    select(LolzThread.observed_at, LolzThread.source_ref, LolzThread.title, LolzThread.body)
                    .order_by(LolzThread.observed_at.desc(), LolzThread.thread_id.desc())
                    .limit(limit)
                )
            ).all()
            dated.extend((seen, f"форум {ref}", f"{title}\n{body}") for seen, ref, title, body in forum)
        dated.sort(key=lambda item: item[0], reverse=True)
        per_channel: dict[str, dict[str, int]] = {}
        text, stats = build_digest(((label, body) for _seen, label, body in dated), channels=per_channel)
        result = {"stats": stats, "digest": text, "channels": channel_report(per_channel)}
        if create and text:
            snap = await tasks.create_task(session, created_by=owner_id, role="finder", goal=GOAL_TEMPLATE + text)
            result["task_id"] = snap.task_id
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Выжимка постов ТГ-каналов для искателя")
    parser.add_argument("--limit", type=int, default=1500)
    parser.add_argument("--since-hours", type=float, default=None)
    parser.add_argument("--create-task", action="store_true")
    parser.add_argument("--with-forum", action="store_true", help="добавить темы форума lolz")
    args = parser.parse_args(argv)
    from swarmdeck.config import load_settings

    settings = load_settings()

    async def go() -> dict:
        engine = make_engine(settings.database_url)
        try:
            return await run(make_sessionmaker(engine), settings.owner_id, limit=args.limit, create=args.create_task, since_hours=args.since_hours, with_forum=args.with_forum)
        finally:
            await engine.dispose()

    result = asyncio.run(go())
    print(result["digest"])
    print(result["stats"], result.get("task_id", ""))
    for item in result.get("channels", []):
        print(
            f"  {item['channel']}: прочитано {item['seen']}, оставлено {item['kept']}, отброшено фильтром {item['filtered']} "
            f"({round(item['filtered_share'] * 100)} %: не по теме {item['off_topic']}), дублей {item['duplicate']}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
