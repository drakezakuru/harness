"""Архив шагов агента: задачи без активности 31 день -> `.tar.zst` (или `.tar.gz`, если zstd недоступен), хранение 12 месяцев."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import shutil
import subprocess
import tarfile
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

INACTIVE_DAYS = 31
RETENTION_DAYS = 366
DISK_ALERT_FREE_RATIO = 0.10
SIZE_ALERT_BYTES = 50 * 1024**3
INDEX_NAME = "index.jsonl"


def cutoff(now: datetime, days: int = INACTIVE_DAYS) -> datetime:
    return now - timedelta(days=days)


def select_inactive(last_activity: Mapping[str, datetime], now: datetime) -> list[str]:
    """task_id задач, чья последняя активность старше окна; результат упорядочен для воспроизводимости."""
    edge = cutoff(now)
    return sorted(task for task, stamp in last_activity.items() if stamp < edge)


def build_tar(task_id: str, events: Iterable[Mapping[str, Any]]) -> tuple[bytes, dict[str, Any]]:
    ordered = sorted(events, key=lambda e: int(e["seq"]))
    body = b"".join(json.dumps(e, ensure_ascii=False, sort_keys=True).encode() + b"\n" for e in ordered)
    manifest = {"task_id": task_id, "count": len(ordered), "sha256": hashlib.sha256(body).hexdigest()}
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, data in (("events.jsonl", body), ("manifest.json", json.dumps(manifest, sort_keys=True).encode())):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue(), manifest


def compress(raw: bytes) -> tuple[bytes, str]:
    if shutil.which("zstd"):
        done = subprocess.run(["zstd", "-q", "-c"], input=raw, capture_output=True, check=True)  # noqa: S603,S607
        return done.stdout, "tar.zst"
    return gzip.compress(raw, mtime=0), "tar.gz"


def decompress(blob: bytes, ext: str) -> bytes:
    if ext == "tar.zst":
        return subprocess.run(["zstd", "-q", "-d", "-c"], input=blob, capture_output=True, check=True).stdout  # noqa: S603,S607
    return gzip.decompress(blob)


def verify(raw: bytes, expected_count: int) -> list[dict[str, Any]]:
    """Сверка количества и sha256 до удаления строк из БД."""
    with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
        body = tar.extractfile("events.jsonl").read()  # type: ignore[union-attr]
        manifest = json.loads(tar.extractfile("manifest.json").read())  # type: ignore[union-attr]
    events = [json.loads(line) for line in body.splitlines() if line]
    if len(events) != expected_count or manifest["count"] != expected_count or hashlib.sha256(body).hexdigest() != manifest["sha256"]:
        raise ValueError("archive verification failed")
    return events


def write_archive(directory: Path, task_id: str, events: list[Mapping[str, Any]], now: datetime) -> Path:
    raw, manifest = build_tar(task_id, events)
    blob, ext = compress(raw)
    verify(decompress(blob, ext), len(events))
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"agent-events-{task_id}.{ext}"
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(blob)
    tmp.replace(path)
    with (directory / INDEX_NAME).open("a", encoding="utf-8") as index:
        index.write(json.dumps({**manifest, "file": path.name, "archived_at": now.isoformat()}, sort_keys=True) + "\n")
    return path


def expired(index_rows: Iterable[Mapping[str, Any]], now: datetime) -> list[str]:
    edge = now - timedelta(days=RETENTION_DAYS)
    return [r["file"] for r in index_rows if datetime.fromisoformat(r["archived_at"]) < edge]


def disk_low(directory: Path) -> bool:
    usage = shutil.disk_usage(directory)
    return usage.free / usage.total < DISK_ALERT_FREE_RATIO


def archive_bytes(directory: Path) -> int:
    return sum(p.stat().st_size for p in directory.iterdir() if p.is_file())


def size_alert(directory: Path, limit: int = SIZE_ALERT_BYTES) -> bool:
    return archive_bytes(directory) >= limit


def read_index(directory: Path) -> list[dict[str, Any]]:
    path = directory / INDEX_NAME
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def restore(directory: Path, task_id: str) -> list[dict[str, Any]]:
    """Читает архив задачи и сверяет количество с индексом; БД не меняется."""
    row = next((r for r in read_index(directory) if r["task_id"] == task_id), None)
    if row is None:
        raise FileNotFoundError(task_id)
    ext = "tar.zst" if row["file"].endswith(".zst") else "tar.gz"
    return verify(decompress((directory / row["file"]).read_bytes(), ext), int(row["count"]))


def purge_expired(directory: Path, now: datetime) -> list[str]:
    rows = read_index(directory)
    gone = set(expired(rows, now))
    for name in gone:
        (directory / name).unlink(missing_ok=True)
    keep = [r for r in rows if r["file"] not in gone]
    (directory / INDEX_NAME).write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in keep), encoding="utf-8")
    return sorted(gone)
