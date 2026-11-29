"""CLI недельного self-review: `python -m swarmdeck.selfreview [опции]`.

Читает агрегаты за окно (по умолчанию 7 суток), формирует markdown с причинами и 3–5
предложениями, пишет файл и (если настроено) артефакт `owner_private`.

Примеры:
    # штатный запуск из systemd/cron: всё берётся из окружения службы
    python -m swarmdeck.selfreview

    # офлайн-прогон на снимке (без БД)
    python -m swarmdeck.selfreview --input examples/selfreview-sample.json --no-artifact

    # разово, с явным каталогом
    python -m swarmdeck.selfreview --out-dir /tmp/selfreview --days 7
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

from swarmdeck.config import ConfigError, read_secret_file
from swarmdeck.core.db import make_engine, make_sessionmaker
from swarmdeck.services.selfreview import (
    WINDOW_DAYS,
    collect_snapshot,
    render_report,
    snapshot_from_mapping,
    snapshot_to_mapping,
    store_artifact,
)


def _env(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


def _owner_id(value: str | None) -> uuid.UUID:
    raw = value or _env("SWARMDECK_OWNER_ID")
    if not raw:
        raise ConfigError("SWARMDECK_OWNER_ID не задан")
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise ConfigError("SWARMDECK_OWNER_ID: не UUID") from None


def _database_url(dsn_file: str | None) -> str:
    """URL asyncpg из файла 600 или из окружения. Значение нигде не печатается."""

    raw: str | None
    if dsn_file:
        raw = read_secret_file("--dsn-file", dsn_file).decode("utf-8").strip()
    else:
        raw = _env("SWARMDECK_DATABASE_URL")
    if not raw:
        raise ConfigError("нужен SWARMDECK_DATABASE_URL или --dsn-file")
    if raw.startswith("postgresql+asyncpg://"):
        return raw
    if raw.startswith("postgresql://"):
        return "postgresql+asyncpg://" + raw.removeprefix("postgresql://")
    if "=" in raw:
        from psycopg.conninfo import conninfo_to_dict
        from sqlalchemy.engine import URL

        parts = {key: str(value) for key, value in conninfo_to_dict(raw).items()}
        return URL.create(
            "postgresql+asyncpg",
            username=parts.get("user"),
            password=parts.get("password"),
            host=parts.get("host"),
            port=int(parts["port"]) if parts.get("port") else None,
            database=parts.get("dbname"),
        ).render_as_string(hide_password=False)
    raise ConfigError("--dsn-file/SWARMDECK_DATABASE_URL: неподдерживаемый формат строки")


def _write_secure(path: Path, data: bytes) -> None:
    if not path.parent.exists():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write")
            view = view[written:]
    finally:
        os.close(fd)


def _report_names(moment: datetime) -> tuple[str, str]:
    iso = moment.isocalendar()
    stem = f"selfreview-{iso.year}-W{iso.week:02d}"
    return f"{stem}.md", f"{stem}.json"


def _parse_now(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ConfigError("--now: нужен ISO-8601") from None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


async def _run(args: argparse.Namespace) -> int:
    now = _parse_now(args.now)
    moment = now or datetime.now(UTC)
    snapshot = None
    if args.input:
        try:
            text = await asyncio.to_thread(Path(args.input).read_text, encoding="utf-8")
            raw = json.loads(text)
        except (OSError, ValueError) as exc:
            print(f"ошибка входа: {type(exc).__name__}", file=sys.stderr)
            return 2
        if not isinstance(raw, dict):
            print("ошибка входа: ожидался JSON-объект", file=sys.stderr)
            return 2
        try:
            snapshot = snapshot_from_mapping(raw, source=f"input:{Path(args.input).name}")
            if now is not None:
                raw = {**raw, "until": moment.isoformat(), "generated_at": moment.isoformat()}
                snapshot = snapshot_from_mapping(raw, source=snapshot.source)
        except (KeyError, TypeError, ValueError) as exc:
            print(f"ошибка входа: {type(exc).__name__}", file=sys.stderr)
            return 2
    else:
        engine = make_engine(_database_url(args.dsn_file), pool_pre_ping=True)
        try:
            sessionmaker = make_sessionmaker(engine)
            async with sessionmaker() as session:
                snapshot = await collect_snapshot(session, now=moment, days=args.days)
        finally:
            await engine.dispose()

    report = render_report(snapshot)
    payload = json.dumps(snapshot_to_mapping(snapshot), ensure_ascii=False, indent=2).encode("utf-8")

    out_dir = Path(args.out_dir or _env("SWARMDECK_SELFREVIEW_DIR") or "selfreview-reports")
    md_name, json_name = _report_names(snapshot.generated_at)
    md_path = Path(args.out) if args.out else out_dir / md_name
    json_path = md_path.with_suffix(".json") if args.out else out_dir / json_name
    if not args.no_file:
        _write_secure(md_path, report.encode("utf-8"))
        if not args.no_json:
            _write_secure(json_path, payload)

    artifact_id: str | None = None
    artifact_dir = args.artifact_dir or _env("SWARMDECK_ARTIFACT_DIR")
    if not args.no_artifact and artifact_dir:
        owner_raw = args.owner_id or _env("SWARMDECK_OWNER_ID")
        if not owner_raw:
            print("артефакт не сохранён: не задан SWARMDECK_OWNER_ID/--owner-id", file=sys.stderr)
        else:
            owner = _owner_id(owner_raw)
            engine = None
            try:
                engine = make_engine(_database_url(args.dsn_file), pool_pre_ping=True)
                artifact_id = await store_artifact(
                    make_sessionmaker(engine),
                    content=report.encode("utf-8"),
                    owner_id=owner,
                    created_by=owner,
                    artifact_dir=artifact_dir,
                )
            except Exception as exc:  # noqa: BLE001 — отчёт на диске важнее артефакта
                print(f"артефакт не сохранён: {type(exc).__name__}", file=sys.stderr)
            finally:
                if engine is not None:
                    await engine.dispose()

    print(
        f"selfreview: неделя {snapshot.generated_at.isocalendar().year}-W"
        f"{snapshot.generated_at.isocalendar().week:02d}; "
        f"failed {snapshot.failed_count}, cancelled {snapshot.cancelled_count}, "
        f"всего ${snapshot.total_cost_usd:.2f}"
        + (f"; файл {md_path}" if not args.no_file else "")
        + (f"; артефакт {artifact_id}" if artifact_id else "")
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m swarmdeck.selfreview",
        description="Недельный self-review роя: failed/cancelled, причины, стоимость, 3–5 предложений.",
    )
    parser.add_argument("--days", type=int, default=WINDOW_DAYS, help="размер окна в сутках (по умолчанию 7)")
    parser.add_argument("--now", help="конец окна, ISO-8601 (по умолчанию текущий момент UTC)")
    parser.add_argument("--input", help="JSON-снимок вместо запроса к БД")
    parser.add_argument("--dsn-file", help="файл 600 со строкой подключения (URL asyncpg или libpq)")
    parser.add_argument("--out-dir", help="каталог файлов отчёта")
    parser.add_argument("--out", help="явный путь markdown-файла")
    parser.add_argument("--no-file", action="store_true", help="не писать markdown на диск")
    parser.add_argument("--no-json", action="store_true", help="не писать JSON-снимок рядом с markdown")
    parser.add_argument("--artifact-dir", help="каталог хранилища артефактов (по умолчанию из окружения)")
    parser.add_argument("--owner-id", help="UUID владельца артефакта")
    parser.add_argument("--no-artifact", action="store_true", help="не сохранять артефакт в БД")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.days < 1 or args.days > 90:
        print("--days: нужно от 1 до 90", file=sys.stderr)
        return 2
    try:
        return asyncio.run(_run(args))
    except ConfigError as exc:
        print(f"ошибка: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())



__all__ = ["build_parser", "main"]