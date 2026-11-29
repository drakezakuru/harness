"""Загрузка пула прокси из JSON-файла: `python -m swarmdeck.ops.claim_load_proxies ФАЙЛ [--apply]`.

Формат входа — список объектов:

    [{"host": "proxy1.example.com", "port": 8080, "kind": "http", "country": "US", "secret_ref": "proxy1.pass", "label": "US-1"}, ...]

- `kind` — протокол: http/https/socks5 (по умолчанию http); `country` — ISO-код, необязателен; `label` — метка,
  по умолчанию `host:port`.
- Прокси с авторизацией НЕ вшивают пароль в адрес: `user:pass@host:port` отклоняется той же проверкой, что ждёт
  живая приёмка (422 на API). Авторизация — только через `secret_ref`: ИМЯ файла в `/etc/swarmdeck/secrets/proxies/`
  (права 600), само значение пароля сюда не кладётся и не печатается (п. B1).
- Идемпотентно: уже известный endpoint пропускается («уже был»), файл можно подавать повторно.
- Без `--apply` — предпросмотр без записи в БД. Подключение — из тех же переменных окружения, что и у службы.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import make_engine, make_sessionmaker, transaction
from swarmdeck.services import claim_pipeline
from swarmdeck.wire.errors import ErrorCode, SwarmError

MAX_ENTRIES = 1000
REQUIRED = ("host", "port", "kind")


class _Preview(Exception):
    """Внутренний сигнал отката транзакции в режиме предпросмотра."""


def parse_entries(raw: Any) -> list[dict[str, Any]]:
    """Разбор и структурная проверка JSON: список объектов с host/port/kind; лишние поля отклоняются."""
    if not isinstance(raw, list):
        raise ValueError("ожидается список объектов")
    if len(raw) > MAX_ENTRIES:
        raise ValueError(f"слишком много записей: {len(raw)} > {MAX_ENTRIES}")
    allowed = {"host", "port", "kind", "country", "secret_ref", "label"}
    entries: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"запись {index}: не объект")
        extra = set(item) - allowed
        if extra:
            raise ValueError(f"запись {index}: лишние поля {sorted(extra)}")
        missing = [name for name in REQUIRED if name not in item]
        if missing:
            raise ValueError(f"запись {index}: нет полей {missing}")
        host, port, kind = item["host"], item["port"], item["kind"]
        if not isinstance(host, str) or not host.strip():
            raise ValueError(f"запись {index}: host не строка")
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError(f"запись {index}: port вне 1..65535")
        if kind not in claim_pipeline.PROTOCOLS:
            raise ValueError(f"запись {index}: kind не из {claim_pipeline.PROTOCOLS}")
        for name in ("country", "secret_ref", "label"):
            if name in item and item[name] is not None and not isinstance(item[name], str):
                raise ValueError(f"запись {index}: {name} не строка")
        entries.append(
            {
                "host": host.strip(),
                "port": port,
                "kind": kind,
                "country": (item.get("country") or "").strip() or None,
                "secret_ref": (item.get("secret_ref") or "").strip() or None,
                "label": (item.get("label") or "").strip() or f"{host.strip()}:{port}",
            }
        )
    return entries


async def load_entries(
    sm: async_sessionmaker[AsyncSession], entries: list[dict[str, Any]], *, apply: bool
) -> list[str]:
    """Кладёт записи в пул (каждая — своей транзакцией: одна плохая не роняет пачку) и возвращает строки отчёта."""
    report: list[str] = []
    for entry in entries:
        endpoint = f"{entry['host']}:{entry['port']}"
        try:
            async with transaction(sm) as session:
                view = await claim_pipeline.add_proxy(
                    session,
                    label=entry["label"],
                    endpoint=endpoint,
                    protocol=entry["kind"],
                    country=entry["country"],
                )
                if entry["secret_ref"] is not None:
                    view = await claim_pipeline.set_proxy_secret_ref(
                        session, uuid.UUID(view["proxy_id"]), entry["secret_ref"]
                    )
                if not apply:
                    raise _Preview  # откат транзакции: это предпросмотр
        except _Preview:
            report.append(f"{endpoint} будет добавлен")
            continue
        except SwarmError as exc:
            if exc.code == ErrorCode.state_conflict:
                report.append(f"{endpoint} уже был")
            else:
                fields = ",".join(f.field for f in exc.field_errors) or exc.code.value
                report.append(f"{endpoint} отклонён: {fields}")
            continue
        report.append(f"{endpoint} добавлен ({view['proxy_id'][:8]}, secret_ref: {'да' if entry['secret_ref'] else 'нет'})")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m swarmdeck.ops.claim_load_proxies", description=__doc__.split("\n")[0]
    )
    parser.add_argument("file", type=Path, help="JSON-файл со списком прокси")
    parser.add_argument("--apply", action="store_true", help="записать в БД (по умолчанию — предпросмотр)")
    args = parser.parse_args(argv)

    if not args.file.is_file():
        print(f"файл не найден: {args.file}", file=sys.stderr)
        return 2
    try:
        entries = parse_entries(json.loads(args.file.read_text(encoding="utf-8")))
    except (ValueError, json.JSONDecodeError) as exc:
        print(f"ошибка входного файла: {exc}", file=sys.stderr)
        return 2

    from swarmdeck.config import ConfigError, load_settings

    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"ошибка настройки: {exc}", file=sys.stderr)
        return 2

    async def run() -> list[str]:
        engine = make_engine(settings.database_url)
        try:
            return await load_entries(make_sessionmaker(engine), entries, apply=args.apply)
        finally:
            await engine.dispose()

    for line in asyncio.run(run()):
        print(line)
    print(f"записей: {len(entries)}; режим: {'применено' if args.apply else 'предпросмотр'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
