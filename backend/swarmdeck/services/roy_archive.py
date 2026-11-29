# SPDX-License-Identifier: AGPL-3.0-or-later
"""Архив событий роя: горячее окно 30 дней в БД, старше — локальный `tar.gz` по месяцам навсегда.

Решение владельца (МАСТЕР-РОЙ, волна 6):

* горячие события (`roy_agent_events`) читаются панелью и SSE 30 дней;
* всё старше 30 дней переносится в `<архив>/roy-events-YYYY-MM.tar.gz`;
* архив локальный, по одному файлу на календарный месяц, хранится навсегда;
* перенос запускает ежедневный systemd-таймер на CHI1 (`deploy/roy-archive`),
  повторный запуск идемпотентен: события дедуплицируются по `event_id`, строки БД
  удаляются только после записи и проверки архива.

Внутри архива два файла: `events.jsonl` (по одному событию в строке, UTF-8) и
`manifest.json` (месяц, число событий, границы по времени, sha256 `events.jsonl`).
Сборка воспроизводима: mtime/uid/gid обнулены, JSON сортирует ключи.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import json
import os
import re
import tarfile
import uuid
import zlib
from collections.abc import AsyncIterator, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import BigInteger, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

SCHEMA_VERSION = "roy-events-archive-1"
HOT_DAYS = 30
ARCHIVE_ENV = "SWARMDECK_ROY_ARCHIVE_DIR"
DEFAULT_ARCHIVE_DIR = "/srv/swarmdeck/data/roy-events-archive"
MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
ARCHIVE_RE = re.compile(r"^roy-events-(\d{4}-\d{2})\.tar\.gz$")
MAX_MANIFEST_BYTES = 64 * 1024
MAX_ARCHIVE_EVENT_BYTES = 4096
DEFAULT_BATCH = 10_000

_EVENT_FIELDS = ("event_id", "job_id", "node_id", "kind", "payload", "at")


class ArchiveError(RuntimeError):
    """Архив не читается или не совпадает с манифестом: строки БД не удаляются."""


def archive_dir(env: Mapping[str, str] | None = None) -> Path:
    raw = (os.environ if env is None else env).get(ARCHIVE_ENV, "").strip()
    path = Path(raw or DEFAULT_ARCHIVE_DIR)
    if not path.is_absolute():
        raise ValueError(f"{ARCHIVE_ENV}: нужен абсолютный путь")
    return path


def validate_month(month: str) -> str:
    if not isinstance(month, str) or MONTH_RE.fullmatch(month) is None:
        raise ValueError("month")
    return month


def month_bounds(month: str) -> tuple[datetime, datetime]:
    validate_month(month)
    year, number = (int(part) for part in month.split("-"))
    start = datetime(year, number, 1, tzinfo=UTC)
    end = datetime(year + (number == 12), number % 12 + 1, 1, tzinfo=UTC)
    return start, end


def month_of(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("naive datetime")
    return value.astimezone(UTC).strftime("%Y-%m")


def cutoff(now: datetime, hot_days: int = HOT_DAYS) -> datetime:
    if now.tzinfo is None:
        raise ValueError("naive datetime")
    if isinstance(hot_days, bool) or not isinstance(hot_days, int) or hot_days < 0:
        raise ValueError("hot_days")
    return now.astimezone(UTC) - timedelta(days=hot_days)


def archive_name(month: str) -> str:
    return f"roy-events-{validate_month(month)}.tar.gz"


def archive_path(directory: Path, month: str) -> Path:
    return directory / archive_name(month)


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("naive datetime")
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _record_from_row(row: Any) -> dict[str, Any]:
    payload = row.payload if row.payload is not None else {}
    if not isinstance(payload, dict):
        payload = {"value": payload}
    return {
        "event_id": int(row.event_id),
        "job_id": None if row.job_id is None else str(row.job_id),
        "node_id": None if row.node_id is None else str(row.node_id),
        "kind": str(row.kind),
        "payload": payload,
        "at": _iso(row.at),
    }


def normalize_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Полный набор полей события и стабильное представление (для сравнения и дедупликации)."""
    event_id = record.get("event_id")
    if isinstance(event_id, bool) or not isinstance(event_id, int) or event_id < 0:
        raise ArchiveError("event_id")
    at = record.get("at")
    if not isinstance(at, str) or not at:
        raise ArchiveError("at")
    payload = record.get("payload")
    if not isinstance(payload, dict):
        payload = {}
    return {
        "event_id": event_id,
        "job_id": None if record.get("job_id") is None else str(record["job_id"]),
        "node_id": None if record.get("node_id") is None else str(record["node_id"]),
        "kind": str(record.get("kind") or ""),
        "payload": payload,
        "at": at,
    }


def record_key(record: Mapping[str, Any]) -> int:
    return int(record["event_id"])


def merge_records(existing: Iterable[Mapping[str, Any]], fresh: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Слияние без дублей по `event_id`; свежая версия события заменяет старую."""
    merged: dict[int, dict[str, Any]] = {}
    for record in existing:
        item = normalize_record(record)
        merged[record_key(item)] = item
    for record in fresh:
        item = normalize_record(record)
        merged[record_key(item)] = item
    return sorted(merged.values(), key=lambda item: (item["at"], item["event_id"]))


def serialize_event(record: Mapping[str, Any]) -> bytes:
    line = json.dumps(
        normalize_record(record), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    if len(line) > MAX_ARCHIVE_EVENT_BYTES * 64:
        raise ArchiveError("event_too_large")
    return line + b"\n"


def _manifest_bytes(manifest: Mapping[str, Any]) -> bytes:
    return json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def build_archive(records: Iterable[Mapping[str, Any]], month: str) -> tuple[bytes, dict[str, Any]]:
    """Собрать tar.gz в памяти и вернуть (байты, манифест)."""
    validate_month(month)
    items = sorted(
        (normalize_record(record) for record in records),
        key=lambda item: (item["at"], item["event_id"]),
    )
    body = b"".join(serialize_event(item) for item in items)
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "month": month,
        "count": len(items),
        "first_event_at": items[0]["at"] if items else None,
        "last_event_at": items[-1]["at"] if items else None,
        "events_sha256": hashlib.sha256(body).hexdigest(),
        "events_bytes": len(body),
    }
    raw = io.BytesIO()
    with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
            for name, data in (("events.jsonl", body), ("manifest.json", _manifest_bytes(manifest))):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mtime = 0
                info.mode = 0o600
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                tar.addfile(info, io.BytesIO(data))
    return raw.getvalue(), manifest


def _open_archive(path: Path) -> tarfile.TarFile:
    try:
        return tarfile.open(path, mode="r:gz")
    except (OSError, tarfile.TarError) as exc:
        raise ArchiveError("archive_unreadable") from exc


def read_manifest(path: Path) -> dict[str, Any]:
    with _open_archive(path) as tar:
        member = tar.getmember("manifest.json")
        if member.size > MAX_MANIFEST_BYTES:
            raise ArchiveError("manifest_too_large")
        stream = tar.extractfile(member)
        if stream is None:
            raise ArchiveError("manifest_missing")
        try:
            manifest = json.loads(stream.read(MAX_MANIFEST_BYTES + 1))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ArchiveError("manifest_invalid") from exc
    if not isinstance(manifest, dict) or manifest.get("schema_version") != SCHEMA_VERSION:
        raise ArchiveError("manifest_invalid")
    return manifest


def _validate_gzip(path: Path) -> None:
    """Прочитать gzip до конца: так проверяются CRC и длина, а не только распакованный тар."""
    try:
        with gzip.open(path, "rb") as stream:
            while stream.read(64 * 1024):
                pass
    except (OSError, EOFError, gzip.BadGzipFile, zlib.error) as exc:
        raise ArchiveError("archive_unreadable") from exc


def verify_archive(path: Path, month: str | None = None) -> dict[str, Any]:
    """Полная проверка: gzip/tar, состав файлов, манифест, sha256 и разбор каждой строки JSONL."""
    if month is not None:
        validate_month(month)
    _validate_gzip(path)
    with _open_archive(path) as tar:
        names = set(tar.getnames())
        if names != {"events.jsonl", "manifest.json"}:
            raise ArchiveError("archive_members")
        manifest = read_manifest(path)
        stream = tar.extractfile("events.jsonl")
        if stream is None:
            raise ArchiveError("events_missing")
        body = stream.read()
    if month is not None and manifest.get("month") != month:
        raise ArchiveError("month_mismatch")
    if hashlib.sha256(body).hexdigest() != manifest.get("events_sha256"):
        raise ArchiveError("events_sha256")
    lines = body.splitlines()
    if len(lines) != manifest.get("count"):
        raise ArchiveError("count_mismatch")
    seen: set[int] = set()
    first = last = None
    for line in lines:
        try:
            record = json.loads(line)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ArchiveError("events_invalid") from exc
        item = normalize_record(record)
        key = record_key(item)
        if key in seen:
            raise ArchiveError("events_duplicate")
        seen.add(key)
        first = item["at"] if first is None else min(first, item["at"])
        last = item["at"] if last is None else max(last, item["at"])
    if manifest.get("first_event_at") != first or manifest.get("last_event_at") != last:
        raise ArchiveError("bounds_mismatch")
    return {**manifest, "bytes": len(body), "file_bytes": path.stat().st_size}


def read_archive(path: Path, month: str | None = None) -> list[dict[str, Any]]:
    verify_archive(path, month)
    with _open_archive(path) as tar:
        stream = tar.extractfile("events.jsonl")
        if stream is None:
            raise ArchiveError("events_missing")
        return [json.loads(line) for line in stream.read().splitlines()]


def write_archive(path: Path, data: bytes) -> None:
    """Атомарная запись: временный файл рядом, fsync, rename; каталог 0700."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex}")
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


async def _rows(
    session: AsyncSession, start: datetime, upper: datetime, limit: int
) -> list[Any]:
    return list(
        (
            await session.execute(
                text("""
SELECT event_id, job_id, node_id, kind, payload, at
FROM roy_agent_events
WHERE at >= :start AND at < :upper
ORDER BY at, event_id
LIMIT :limit
"""),
                {"start": start, "upper": upper, "limit": limit},
            )
        ).all()
    )


async def archive_month(
    session: AsyncSession,
    month: str,
    *,
    now: datetime | None = None,
    directory: Path | None = None,
    batch_size: int = DEFAULT_BATCH,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Перенести события месяца старше горячего окна. Возвращает отчёт о работе."""
    validate_month(month)
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or not 1 <= batch_size <= 100_000:
        raise ValueError("batch_size")
    current = (now or datetime.now(UTC)).astimezone(UTC)
    limit = cutoff(current)
    start, end = month_bounds(month)
    upper = min(end, limit)
    root = directory or archive_dir()
    path = archive_path(root, month)
    result: dict[str, Any] = {
        "month": month, "archived": 0, "deleted": 0, "skipped": False,
        "archive": str(path), "count": 0, "file_bytes": 0, "sha256": None,
    }
    if start >= upper:
        result["skipped"] = True
        result["reason"] = "nothing_older_than_hot_window"
        return result

    if dry_run:
        count = await session.scalar(
            text("SELECT count(*) FROM roy_agent_events WHERE at >= :start AND at < :upper"),
            {"start": start, "upper": upper},
        )
        result.update(archived=int(count or 0), count=int(count or 0), skipped=True, reason="dry_run")
        return result

    locked = await session.scalar(
        text("SELECT pg_try_advisory_xact_lock(hashtext(:key))"),
        {"key": f"swarmdeck/roy-archive/{month}"},
    )
    if not locked:
        result.update(skipped=True, reason="locked")
        return result

    existing: list[dict[str, Any]] = []
    if path.exists():
        existing = read_archive(path, month)

    batch_size = int(batch_size)
    while True:
        rows = await _rows(session, start, upper, batch_size)
        if not rows:
            break
        fresh = [_record_from_row(row) for row in rows]
        existing = merge_records(existing, fresh)
        data, manifest = build_archive(existing, month)
        write_archive(path, data)
        verified = verify_archive(path, month)
        ids = [int(row.event_id) for row in rows]
        deleted = await session.execute(
            text("DELETE FROM roy_agent_events WHERE event_id = ANY(:ids)").bindparams(
                bindparam("ids", type_=ARRAY(BigInteger))
            ),
            {"ids": ids},
        )
        result["archived"] += len(fresh)
        result["deleted"] += int(deleted.rowcount or 0)
        result.update(count=int(manifest["count"]), file_bytes=verified["file_bytes"], sha256=manifest["events_sha256"])
    if path.exists() and not result["sha256"]:
        verified = verify_archive(path, month)
        result.update(count=int(verified["count"]), file_bytes=verified["file_bytes"], sha256=verified["events_sha256"])
    return result


async def months_to_archive(session: AsyncSession, *, now: datetime | None = None) -> list[str]:
    limit = cutoff((now or datetime.now(UTC)).astimezone(UTC))
    rows = await session.execute(
        text("""
SELECT DISTINCT to_char(date_trunc('month', at), 'YYYY-MM') AS month
FROM roy_agent_events
WHERE at < :limit
ORDER BY month
"""),
        {"limit": limit},
    )
    return [row.month for row in rows]


async def run_daily(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    directory: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Ежедневный проход: все месяцы, где есть события старше горячего окна."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    months = await months_to_archive(session, now=current)
    reports = [
        await archive_month(session, month, now=current, directory=directory, dry_run=dry_run)
        for month in months
    ]
    return {
        "hot_days": HOT_DAYS,
        "cutoff": _iso(cutoff(current)),
        "months": months,
        "archived": sum(report["archived"] for report in reports),
        "deleted": sum(report["deleted"] for report in reports),
        "reports": reports,
    }


def list_archives(directory: Path | None = None) -> list[dict[str, Any]]:
    root = directory or archive_dir()
    if not root.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for path in sorted(root.iterdir(), reverse=True):
        match = ARCHIVE_RE.fullmatch(path.name)
        if match is None or not path.is_file():
            continue
        month = match.group(1)
        stat = path.stat()
        item: dict[str, Any] = {
            "month": month,
            "name": path.name,
            "bytes": stat.st_size,
            "updated_at": datetime.fromtimestamp(stat.st_mtime, UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "corrupt": False,
        }
        try:
            manifest = read_manifest(path)
            item.update(count=int(manifest.get("count", 0)), first_event_at=manifest.get("first_event_at"),
                        last_event_at=manifest.get("last_event_at"))
        except (ArchiveError, OSError, KeyError, ValueError):
            item["corrupt"] = True
        items.append(item)
    return items


async def stream_archive(path: Path, chunk_size: int = 64 * 1024) -> AsyncIterator[bytes]:
    handle = await asyncio.to_thread(open, path, "rb")
    try:
        while chunk := await asyncio.to_thread(handle.read, chunk_size):
            yield chunk
    finally:
        await asyncio.to_thread(handle.close)