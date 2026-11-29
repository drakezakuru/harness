"""Сбор разделов форума lolz: `python -m swarmdeck.ops.lolz_collect [--apply]`.

Без флага — предпросмотр: показывает, что будет прочитано, и ничего не пишет. С `--apply` заводит
источники-разделы и собирает темы в `lolz_threads`. Читаются любые разделы (канон 2026-10-15);
расписание создаётся штатно — новые jobs разрешены.

Токен — в каталоге `SWARMDECK_LOLZ_READER_DIR` (`lolz_api.token`, права 600); в вывод не печатается.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from sqlalchemy import func, select

from swarmdeck.core.db import make_engine, make_sessionmaker, transaction
from swarmdeck.core.models.lolz import LolzThread
from swarmdeck.gateway.safe_fetch import SystemResolver
from swarmdeck.services import collectors
from swarmdeck.services.lolz_forum import ALLOWED_FORUMS, LolzForumReader, LolzIngestion, source_ref
from swarmdeck.wire.errors import SwarmError


async def run(sm, *, apply: bool, forums: tuple[int, ...] = ALLOWED_FORUMS, settings=None) -> dict:
    if settings is None:
        from swarmdeck.config import load_settings

        settings = load_settings()
    if not settings.lolz_reader_dir:
        return {"error": "SWARMDECK_LOLZ_READER_DIR не задан"}
    reader = LolzForumReader(settings.lolz_reader_dir, resolver=SystemResolver())
    ingestion = LolzIngestion(sm, reader)
    result: dict = {"forums": {}}
    for forum_id in forums:
        ref = source_ref(forum_id)
        if apply:
            async with transaction(sm) as session:
                await collectors.register_source(session, ref, "lolz")
            result["forums"][ref] = await ingestion.collect(ref)
        else:
            async with transaction(sm) as session:
                try:
                    state = await collectors.check_source(session, ref)
                except SwarmError:
                    result["forums"][ref] = {"status": "not_registered"}
                    continue
            result["forums"][ref] = {"cursor": state.cursor, "status": state.status.value}
    if apply:
        async with transaction(sm) as session:
            total = await session.scalar(select(func.count()).select_from(LolzThread))
        result["threads_total"] = total
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Сбор разделов форума lolz (без флага — предпросмотр)")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    from swarmdeck.config import load_settings

    settings = load_settings()

    async def go() -> dict:
        engine = make_engine(settings.database_url)
        try:
            return await run(make_sessionmaker(engine), apply=args.apply, settings=settings)
        finally:
            await engine.dispose()

    print(asyncio.run(go()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
