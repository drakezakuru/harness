"""Заведение читателя и каналов для суточного обхода: `python -m swarmdeck.ops.telegram_seed [--apply]` (без флага — предпросмотр).

Создаёт (идемпотентно) запись аккаунта-читателя с безсекретной записью сессии, источники-каналы (`mode=watch`) и суточные расписания.
Вступление в каналы и запись разрешены (канон 2026-10-15). Секреты не трогаются."""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid

from sqlalchemy import select

from swarmdeck.core.db import make_engine, make_sessionmaker, transaction
from swarmdeck.core.models.credentials import CredentialRow
from swarmdeck.core.models.telegram import TelegramRegistry
from swarmdeck.services import telegram as svc
from swarmdeck.services.telegram_runtime import create_schedule
from swarmdeck.wire import telegram as dto

# Каналы владельца (docs/ТГ-ПАРСЕР-КАНАЛЫ-И-СЕССИЯ.md), без повторов. `VIP_Free_Methods` был исключён по старому канону (Ж19);
# с 2026-10-15 фильтр содержимого снят — канал можно вернуть в список решением владельца.
# `ewaysu` добавлен по слову владельца 2026-10-13: канал смешанный; карточные и «абузные» посты с 15.10 собираются штатно.
# `aidvizh_hub` → `aidvizh` 2026-10-16: username aidvizh_hub не существует; владелец подтвердил `aidvizh`.
OWNER_CHANNELS = (
    "Eclipse_Node", "deksden_notes", "valencylab", "v0AiNews", "freeb404f", "no_agi_chat",
    "aidvizh", "AlStack", "nulliix", "jebusblack", "colldoxium", "ewaysu",
)
READER_LABEL = "Читатель (сессия-файл)"
DAY = 86400


async def seed(sm, owner_id: uuid.UUID, channels=OWNER_CHANNELS, *, apply: bool = True) -> dict:
    created_sources: list[str] = []
    async with transaction(sm) as session:
        account = await session.scalar(select(TelegramRegistry).where(
            TelegramRegistry.owner_id == owner_id, TelegramRegistry.kind == "account", TelegramRegistry.label == READER_LABEL))
        existing = {}
        if account is not None:
            rows = await session.scalars(select(TelegramRegistry).where(
                TelegramRegistry.owner_id == owner_id, TelegramRegistry.kind == "source", TelegramRegistry.parent_id == account.id))
            existing = {r.remote_id.lstrip("@").lower() for r in rows}
        missing = [c for c in channels if c.lower() not in existing]
        if not apply:
            return {"account_exists": account is not None, "missing": missing}
        if account is None:
            credential = CredentialRow(credential_id=uuid.uuid4(), provider="telegram", zone="owner", kind="session",
                                       label=READER_LABEL, mask="")
            session.add(credential)
            await session.flush()
            account = await svc.register(session, owner_id, dto.RegistryInput(
                kind="account", label=READER_LABEL, credential_id=credential.credential_id, enabled=True))
        for name in missing:
            source = await svc.register(session, owner_id, dto.RegistryInput(
                kind="source", label=name, parent_id=account.id, remote_id="@" + name, enabled=True,
                settings={"mode": "watch", "poll_seconds": DAY}))
            await create_schedule(session, owner_id, dto.ScheduleInput(
                kind="watch", subject_id=source.id, interval_seconds=DAY, enabled=True))
            created_sources.append(name)
    return {"account_exists": True, "created": created_sources}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Читатель и каналы для обхода (по умолчанию — предпросмотр)")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    from swarmdeck.config import load_settings

    settings = load_settings()

    async def run() -> dict:
        engine = make_engine(settings.database_url)
        try:
            return await seed(make_sessionmaker(engine), settings.owner_id, apply=args.apply)
        finally:
            await engine.dispose()

    print(asyncio.run(run()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
