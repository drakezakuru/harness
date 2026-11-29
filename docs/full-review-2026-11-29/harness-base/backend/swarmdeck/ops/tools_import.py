"""Импорт ключей владельца в реестр инструментов: `python -m swarmdeck.ops.tools_import [--file ПУТЬ] [--apply]`.

Читает `api-keys.env`, кладёт ключи зашифрованными в реестр ключей и заводит ВЫКЛЮЧЕННЫЕ инструменты (цена не задана → вызов
платного инструмента отказывается, пока владелец не укажет цену и не включит). Идемпотентно. Печатает только провайдера,
маску (последние символы) и id; значения ключей не выводятся и не логируются. Без `--apply` — предпросмотр."""

from __future__ import annotations

import argparse
import asyncio
import re
import uuid
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select

from swarmdeck.core.crypto import CryptoKeyRing, SecretValue, read_external_key
from swarmdeck.core.db import make_engine, make_sessionmaker, transaction
from swarmdeck.core.models.credentials import CredentialRow
from swarmdeck.services import credentials, tool_registry

DEFAULT_FILE = "/etc/swarmdeck/secrets/owner_api_keys/api-keys.env"
# переменная → (провайдер, подпись ключа, инструмент: (имя, адаптер, адрес) или None — ключ без инструмента)
MAPPING: dict[str, tuple[str, str, tuple[str, str, str] | None]] = {
    "PARALLEL_API_KEY": ("parallel", "Parallel Search", ("parallel-search", "parallel_search", "https://api.parallel.ai")),
    "TINYFISH_API_KEY": ("tinyfish", "TinyFish", ("tinyfish-agent", "tinyfish", "https://agent.tinyfish.ai")),
    "X_API_BEARER_TOKEN": ("x", "X API bearer", ("x-search", "x_recent_search", "https://api.x.com")),
    "X_API_CONSUMER_KEY": ("x", "X API consumer key", None),
    "X_API_SECRET_KEY": ("x", "X API consumer secret", None),
}
# цена единицы (запрос / шаг / пост) — решение владельца Ж54; новый инструмент заводится с ней, но выключенным
UNIT_PRICES = {"parallel_search": Decimal("0.001"), "tinyfish": Decimal("0.016"), "x_recent_search": Decimal("0.005")}
_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")


def parse_env(text: str) -> dict[str, str]:
    """Только известные переменные с непустым значением; кавычки по краям снимаются."""
    found: dict[str, str] = {}
    for line in text.splitlines():
        match = _LINE.match(line)
        if match is None or match.group(1) not in MAPPING:
            continue
        value = match.group(2)
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if value:
            found[match.group(1)] = value
    return found


def _label(var: str) -> str:
    return f"{MAPPING[var][1]} (импорт {var})"


async def import_keys(sm, *, values: dict[str, str], keys: CryptoKeyRing, hmac_key: bytes, hmac_version: int, actor_id, apply: bool) -> list[str]:
    """Строки отчёта «провайдер …маска credential_id tool_id»; секреты в отчёт не попадают."""
    report: list[str] = []
    for var in MAPPING:
        if var not in values:
            continue
        provider, _, tool = MAPPING[var]
        label = _label(var)
        async with transaction(sm) as session:
            row = await session.scalar(select(CredentialRow).where(CredentialRow.provider == provider, CredentialRow.label == label))
            status = "уже был"
            if row is None and apply:
                created = await credentials.ingest_credential(
                    session, provider=provider, kind="api_key", label=label, secret=SecretValue(values[var]), master_keys=keys,
                    hmac_key=hmac_key, hmac_version=hmac_version, actor_id=str(actor_id), owner_authorized=True,
                    provenance="owner api-keys.env",
                )
                credential_id, mask, status = created.credential_id, created.mask, "добавлен"
            elif row is None:
                credential_id, mask, status = "-", "", "будет добавлен"
            else:
                credential_id, mask = str(row.credential_id), row.mask
            tool_id = "-"
            if tool is not None:
                name, adapter, base_url = tool
                existing = await tool_registry.get_tool_by_name(session, name)
                if existing is not None:
                    tool_id = str(existing.tool_id)
                elif apply and credential_id != "-":
                    made = await tool_registry.create_tool(
                        session, actor_id=actor_id, name=name, adapter=adapter, base_url=base_url, credential_id=uuid.UUID(str(credential_id)),
                        price_per_call_usd=UNIT_PRICES[adapter],
                    )
                    tool_id = str(made.tool_id)
        report.append(f"{provider} …{mask} {status} credential={credential_id} tool={tool_id}")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Импорт ключей в реестр инструментов (по умолчанию — предпросмотр)")
    parser.add_argument("--file", default=DEFAULT_FILE)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    from swarmdeck.config import load_settings

    settings = load_settings()
    if settings.master_key_file is None or settings.hmac_key_file is None:
        print("ключи шифрования не настроены")
        return 2
    path = Path(args.file)
    if not path.is_file():
        print(f"файл не найден: {path}")
        return 2
    values = parse_env(path.read_text(encoding="utf-8"))
    keys = CryptoKeyRing({1: read_external_key(settings.master_key_file)}, 1)
    hmac_key = read_external_key(settings.hmac_key_file)

    async def run() -> list[str]:
        engine = make_engine(settings.database_url)
        try:
            return await import_keys(
                make_sessionmaker(engine), values=values, keys=keys, hmac_key=hmac_key, hmac_version=settings.hmac_key_version,
                actor_id=settings.owner_id, apply=args.apply,
            )
        finally:
            await engine.dispose()

    for line in asyncio.run(run()):
        print(line)
    print(f"найдено ключей: {len(values)}; режим: {'применено' if args.apply else 'предпросмотр'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
