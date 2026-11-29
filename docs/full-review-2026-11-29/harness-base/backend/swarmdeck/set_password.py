"""Задать или сменить пароль владельца: `python -m swarmdeck.set_password` (смена гасит все сессии).

Пароль — из файла `SWARMDECK_NEW_PASSWORD_FILE` (права 600) или вводится скрыто дважды; в аргументах и логах его нет."""

from __future__ import annotations

import asyncio
import getpass
import os
import sys

from swarmdeck.config import ConfigError, load_settings, read_secret_file
from swarmdeck.core.db import make_engine, make_sessionmaker, transaction
from swarmdeck.services.owner_sessions import MIN_PASSWORD, OwnerSessions
from swarmdeck.wire.errors import SwarmError


def read_password(env: dict[str, str] | None = None) -> str:
    env = dict(os.environ) if env is None else env
    path = env.get("SWARMDECK_NEW_PASSWORD_FILE", "").strip()
    if path:
        return read_secret_file("SWARMDECK_NEW_PASSWORD_FILE", path).decode("utf-8")
    first = getpass.getpass("Новый пароль: ")
    if first != getpass.getpass("Ещё раз: "):
        raise ConfigError("пароли не совпали")
    return first


async def apply(sessions: OwnerSessions, password: str) -> None:
    async with transaction(sessions.sessionmaker) as session:
        await sessions.set_password(session, password)


async def _run(password: str) -> None:
    settings = load_settings()
    engine = make_engine(settings.database_url, pool_pre_ping=True)
    try:
        await apply(OwnerSessions(make_sessionmaker(engine), owner_id=settings.owner_id, csrf_key=settings.csrf_key), password)
    finally:
        await engine.dispose()


def main() -> int:
    try:
        password = read_password()
        if len(password) < MIN_PASSWORD:
            raise ConfigError(f"пароль короче {MIN_PASSWORD} символов")
        asyncio.run(_run(password))
    except (ConfigError, SwarmError, UnicodeDecodeError) as exc:
        print(f"Пароль не задан: {type(exc).__name__}", file=sys.stderr)
        return 2
    print("Пароль владельца задан; прежние сессии закрыты.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
