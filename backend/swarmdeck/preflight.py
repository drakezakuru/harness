"""Проверка перед стартом: схема БД на месте и читается рабочей ролью. Без неё процесс падал бы на первом запросе с трассировкой,
а владелец не понял бы, что не выполнены миграции."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.core.db import transaction
from swarmdeck.core.models import Base

HINT = "выполните миграции (alembic upgrade head от роли владельца схемы) и проверьте, что процесс подключён логином роли swarmdeck_runtime; затем python -m swarmdeck.doctor"


async def missing_tables(sessionmaker: async_sessionmaker[AsyncSession]) -> list[str]:
    """Таблицы моделей, которых нет или которые рабочая роль не может читать (по одной транзакции на таблицу: сбой не отравляет остальные)."""
    missing: list[str] = []
    for name in sorted(Base.metadata.tables):
        try:
            async with transaction(sessionmaker) as session:
                await session.execute(text(f'SELECT 1 FROM "{name}" LIMIT 0'))
        except ProgrammingError:  # нет таблицы (42P01) или нет права чтения (42501); прочие ошибки — это недоступная база
            missing.append(name)
    return missing


async def check(sessionmaker: async_sessionmaker[AsyncSession]) -> str | None:
    """Понятное сообщение о том, почему стартовать нельзя, или `None`."""
    try:
        missing = await missing_tables(sessionmaker)
    except (DBAPIError, OSError):
        return "база недоступна с этими настройками (адрес, логин, пароль)"
    if not missing:
        return None
    shown = ", ".join(missing[:5]) + (f" и ещё {len(missing) - 5}" if len(missing) > 5 else "")
    return f"в базе нет нужных таблиц или нет права читать их ({shown}): {HINT}"


async def check_hmac_version(
    sessionmaker: async_sessionmaker[AsyncSession], configured: int, *, keys: CryptoKeyRing | None = None, hmac_key: bytes | None = None
) -> str | None:
    """Хранимые отпечатки должны быть посчитаны ключом той версии, что в настройках, и самим этим ключом: иначе дубли секретов
    не находятся. Если переданы ключи, отпечатки сверяются расшифровкой (ловит новый файл ключа под прежним номером версии)."""
    from swarmdeck.services.credentials import hmac_versions_in_use, verify_hmac_fingerprints

    async with transaction(sessionmaker) as session:
        used = await hmac_versions_in_use(session)
        stale = sorted(used - {configured})
        if stale:
            return (
                f"отпечатки секретов посчитаны ключом версии {', '.join(map(str, stale))}, а в настройках версия {configured}: "
                "выполните python -m swarmdeck.rotate_hmac или верните прежние ключ и версию"
            )
        if keys is None or hmac_key is None:
            return None
        result = await verify_hmac_fingerprints(session, master_keys=keys, hmac_key=hmac_key)
    if result.mismatched:
        return (
            f"ключ отпечатков не подходит к сохранённым отпечаткам ({result.mismatched} из {result.checked}): "
            "верните прежний файл ключа или выполните python -m swarmdeck.rotate_hmac с новым ключом"
        )
    return None
