#!/usr/bin/env python3
"""Регистрирует exact-мосты малого loop как источники моделей (L10-SMALL-MODEL).

Ключи мостов читаются из clients.json (файлы 600) в память и принимаются в домен ключей C18:
в базе остаётся только ciphertext под мастер-ключом. Ручная правка секретов не выполняется.
После регистрации — живая проба генерации каждого моста и явная пометка здоровья; overrides
ролей малого loop переводятся на рабочий алиас. Итог — receipt JSON без секретов.

Запуск (из корня репозитория, окружение службы):
    SWARMDECK_DATABASE_URL=… SWARMDECK_MASTER_KEY_FILE=… SWARMDECK_HMAC_KEY_FILE=… \
    SWARMDECK_OWNER_ID=… SWARMDECK_BRIDGE_URLS=http://127.0.0.1:12081/v1,http://127.0.0.1:12082/v1 \
    python3 deploy/register_small_model_sources.py --receipt /path/receipt.json

Код выхода: 0 — рабочий алиас (--working-alias) прошёл пробу генерации; 2 — настройка/регистрация
не удалась; 1 — маршрут зарегистрирован, но проба не прошла (помечен явно, тихой подмены нет).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

from dontdo.guards.network import allowed_bridge_url  # noqa: E402
from swarmdeck.core.crypto import CryptoKeyRing, SecretValue, read_external_key  # noqa: E402
from swarmdeck.core.db import make_engine, make_sessionmaker, transaction  # noqa: E402
from swarmdeck.gateway.bridge_probe import probe_generation  # noqa: E402
from swarmdeck.gateway.models import Secret  # noqa: E402
from swarmdeck.services import small_model_sources  # noqa: E402


def _client_secret(clients_json: Path, client_name: str) -> SecretValue:
    data = json.loads(clients_json.read_text(encoding="utf-8"))
    value = data.get(client_name)
    if not isinstance(value, str) or not value:
        raise SystemExit(f"register_small_model_sources: в {clients_json} нет клиента {client_name!r}")
    return SecretValue(value)


def _availability(probe) -> str:
    """Итог пробы → здоровье домена ключей: working не объявляется без генерации (→ B49)."""
    if probe.ok:
        return "healthy"
    if probe.http_status == 401:
        return "dead"
    return "transient"


async def run(args: argparse.Namespace) -> int:
    database_url = os.environ.get("SWARMDECK_DATABASE_URL", "").strip()
    master_file = os.environ.get("SWARMDECK_MASTER_KEY_FILE", "").strip()
    hmac_file = os.environ.get("SWARMDECK_HMAC_KEY_FILE", "").strip()
    owner_raw = os.environ.get("SWARMDECK_OWNER_ID", "").strip()
    if not database_url or not master_file or not hmac_file or not owner_raw:
        print("register_small_model_sources: нужны SWARMDECK_DATABASE_URL, SWARMDECK_MASTER_KEY_FILE, "
              "SWARMDECK_HMAC_KEY_FILE, SWARMDECK_OWNER_ID", file=sys.stderr)
        return 2
    try:
        owner_id = uuid.UUID(owner_raw)
    except ValueError:
        print("register_small_model_sources: SWARMDECK_OWNER_ID не UUID", file=sys.stderr)
        return 2
    missing = [r.base_url for r in small_model_sources.ROUTES if not allowed_bridge_url(r.base_url)]
    if missing:
        print(f"register_small_model_sources: SWARMDECK_BRIDGE_URLS не содержит {missing} — источник kind=bridge "
              "не создаётся без allowlist владельца", file=sys.stderr)
        return 2
    keys = CryptoKeyRing({1: read_external_key(master_file)}, 1)
    hmac_key = read_external_key(hmac_file)
    engine = make_engine(database_url, pool_pre_ping=True)
    sessionmaker = make_sessionmaker(engine)
    receipt: dict = {"routes": [], "env_agent_model": os.environ.get("SWARMDECK_AGENT_MODEL", "").strip() or None}
    working_ok = False
    try:
        for route, clients_json, client_name in (
            (small_model_sources.PRIMARY_ROUTE, args.primary_clients_json, args.primary_client),
            (small_model_sources.RESERVE_ROUTE, args.reserve_clients_json, args.reserve_client),
        ):
            entry: dict = {"alias": route.alias, "upstream_model": route.upstream_model, "base_url": route.base_url,
                           "reserve": route.reserve}
            secret = _client_secret(clients_json, client_name)
            try:
                # Проба до приёма: ingest_credential стирает переданный SecretValue, а ключ для пробы
                # нужен живым. Проба — синтетическая, секрет уходит только на loopback-мост владельца.
                probe = await probe_generation(route.base_url, model=route.upstream_model, api_key=Secret(secret.reveal_bytes().decode()))
                async with transaction(sessionmaker) as session:
                    registration = await small_model_sources.register_route(
                        session, route, secret=secret, master_keys=keys, hmac_key=hmac_key,
                        actor_id=args.actor,
                    )
                async with transaction(sessionmaker) as session:
                    registration = await small_model_sources.mark_route_health(
                        session, registration, _availability(probe), actor_id=args.actor,
                    )
                entry.update({
                    "registered": True, "created": registration.created,
                    "credential_id": registration.credential.credential_id,
                    "source_id": registration.source.source_id,
                    "credential_health": registration.credential.technical_health,
                    "source_health": registration.source.technical_health,
                    "probe": probe.as_dict(),
                })
                if route.alias == args.working_alias:
                    working_ok = probe.ok
            finally:
                secret.clear()
            receipt["routes"].append(entry)
        if working_ok and not args.skip_overrides:
            async with transaction(sessionmaker) as session:
                settings = await small_model_sources.apply_role_aliases(
                    session, args.working_alias,
                    roles=tuple(args.roles.split(",")), actor_id=owner_id,
                )
            receipt["overrides"] = {"revision": settings.revision, "roles": args.roles.split(","),
                                    "alias": args.working_alias}
        else:
            receipt["overrides"] = {"skipped": True,
                                    "reason": "working_alias_unavailable" if not working_ok else "skip_overrides"}
    finally:
        await engine.dispose()
    text = json.dumps(receipt, ensure_ascii=False, indent=1)
    if args.receipt:
        args.receipt.write_text(text + "\n", encoding="utf-8")
        args.receipt.chmod(0o600)
    print(text)
    return 0 if working_ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--primary-clients-json", type=Path, default=Path("/opt/own-opus-exact-20261116/clients.json"))
    parser.add_argument("--primary-client", default="main")
    parser.add_argument("--reserve-clients-json", type=Path, default=Path("/opt/small-model-reserve-12082/clients.json"))
    parser.add_argument("--reserve-client", default="swarmdeck")
    parser.add_argument("--roles", default="researcher,finder", help="роли малого loop, переводимые на рабочий алиас")
    parser.add_argument("--working-alias", default=small_model_sources.PRIMARY_ROUTE.alias,
                        choices=[r.alias for r in small_model_sources.ROUTES],
                        help="рабочий алиас для overrides; явный выбор резерва — не тихая подмена")
    parser.add_argument("--actor", default="small-model-bootstrap")
    parser.add_argument("--receipt", type=Path, default=None)
    parser.add_argument("--skip-overrides", action="store_true")
    return asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
