# SPDX-License-Identifier: AGPL-3.0-or-later
"""CLI отправки opt-in телеметрии: `python -m swarmdeck.services.roy_telemetry_cli drain`.

Строка подключения — `SWARMDECK_DATABASE_URL`; приёмник — `SWARMDECK_TELEMETRY_ENDPOINT`;
токен — файл `SWARMDECK_TELEMETRY_TOKEN_FILE` (по умолчанию
`/srv/swarmdeck/secrets/telemetry-token`, права 600). Телеметрия выключена — команда
ничего не отправляет. Секреты не печатаются.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

from swarmdeck.core.db import make_engine, make_sessionmaker, transaction
from swarmdeck.services import roy_telemetry


def _database_url() -> str:
    value = os.environ.get("SWARMDECK_DATABASE_URL", "").strip()
    if not value:
        raise SystemExit("SWARMDECK_DATABASE_URL не задан")
    return value


async def _drain(limit: int) -> dict:
    engine = make_engine(_database_url())
    sessionmaker = make_sessionmaker(engine)
    try:
        async with transaction(sessionmaker) as session:
            return await roy_telemetry.drain(session, limit=limit)
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="roy-telemetry", description="Отправка opt-in телеметрии")
    parser.add_argument("command", choices=("drain",), nargs="?", default="drain")
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 1000:
        print("ошибка: --limit 1..1000", file=sys.stderr)
        return 2
    print(json.dumps(asyncio.run(_drain(args.limit)), ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())