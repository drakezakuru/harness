"""Ротация HMAC-ключа отпечатков секретов: `python -m swarmdeck.rotate_hmac` (службу остановить; затем сменить файл ключа и версию).

Берёт новый ключ из `SWARMDECK_NEW_HMAC_KEY_FILE` (права 600) и номер из `SWARMDECK_NEW_HMAC_KEY_VERSION`; мастер-ключ — из
`SWARMDECK_MASTER_KEY_FILE`. Секреты расшифровываются только в памяти. Всё или ничего: при ошибке ничего не меняется."""

from __future__ import annotations

import asyncio
import os
import sys

from swarmdeck.config import ConfigError, load_settings
from swarmdeck.core.crypto import CryptoConfigurationError, CryptoKeyRing, read_external_key
from swarmdeck.core.db import make_engine, make_sessionmaker, transaction
from swarmdeck.services.credentials import rotate_hmac_fingerprints
from swarmdeck.wire.errors import SwarmError


async def _run(master_file: str, new_key: bytes, version: int) -> int:
    settings = load_settings()
    engine = make_engine(settings.database_url, pool_pre_ping=True)
    try:
        keys = CryptoKeyRing({1: read_external_key(master_file)}, 1)
        async with transaction(make_sessionmaker(engine)) as session:
            return await rotate_hmac_fingerprints(session, master_keys=keys, new_hmac_key=new_key, new_version=version)
    finally:
        await engine.dispose()


def main() -> int:
    try:
        settings = load_settings()
        new_file = os.environ.get("SWARMDECK_NEW_HMAC_KEY_FILE", "").strip()
        if settings.master_key_file is None or not new_file:
            raise ConfigError("нужны SWARMDECK_MASTER_KEY_FILE и SWARMDECK_NEW_HMAC_KEY_FILE")
        version = int(os.environ.get("SWARMDECK_NEW_HMAC_KEY_VERSION", ""))
        count = asyncio.run(_run(settings.master_key_file, read_external_key(new_file), version))
    except (ConfigError, SwarmError, CryptoConfigurationError, ValueError) as exc:
        print(f"Ротация не выполнена: {type(exc).__name__}", file=sys.stderr)
        return 2
    print(f"Пересчитано отпечатков: {count}. Теперь укажите новый файл ключа в SWARMDECK_HMAC_KEY_FILE и версию в SWARMDECK_HMAC_KEY_VERSION.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
