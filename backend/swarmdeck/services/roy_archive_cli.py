# SPDX-License-Identifier: AGPL-3.0-or-later
"""CLI ежедневного переноса событий роя в месячный архив.

Запускается systemd-таймером на CHI1:
`python -m swarmdeck.services.roy_archive_cli [--dry-run] [--month YYYY-MM]`.

Строка подключения — `SWARMDECK_DATABASE_URL` из окружения службы (файл 600),
каталог архива — `SWARMDECK_ROY_ARCHIVE_DIR` (по умолчанию
`/srv/swarmdeck/data/roy-events-archive`). Секреты не печатаются.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

from swarmdeck.core.db import make_engine, make_sessionmaker, transaction
from swarmdeck.services import roy_archive


def _database_url() -> str:
    value = os.environ.get("SWARMDECK_DATABASE_URL", "").strip()
    if not value:
        raise SystemExit("SWARMDECK_DATABASE_URL не задан")
    return value


async def _run(args: argparse.Namespace) -> dict:
    engine = make_engine(_database_url())
    sessionmaker = make_sessionmaker(engine)
    try:
        async with transaction(sessionmaker) as session:
            if args.month:
                return await roy_archive.archive_month(
                    session, args.month, dry_run=args.dry_run
                )
            return await roy_archive.run_daily(session, dry_run=args.dry_run)
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="roy-archive", description="Архив событий роя по месяцам")
    parser.add_argument("--month", default="", help="только один месяц YYYY-MM (по умолчанию все старые)")
    parser.add_argument("--dry-run", action="store_true", help="посчитать, ничего не писать и не удалять")
    args = parser.parse_args(argv)
    try:
        report = asyncio.run(_run(args))
    except (ValueError, roy_archive.ArchiveError) as exc:
        print(f"ошибка архива: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())