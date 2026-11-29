"""L1-3B: снапшоты проекта и их чистка по срокам 10/7 дней.

Снапшот — локальная копия затронутых путей внутри корня проекта (полный дамп не нужен,
`ПЛАНЫ-ЧАСТЕЙ.md` §C21). Хранилище держит две категории с разными сроками жизни:

* ``snapshot`` (он же ``daily``) — обычные/суточные снапшоты, **10 дней**;
* ``pre_operation`` (он же ``trash``) — транзитные снапшоты перед мутацией и корзина удалённого,
  **7 дней**.

`SnapshotStore.create` копирует источник (файл/каталог) или синтетическую нагрузку, а
`SnapshotStore.prune` удаляет всё, что старше срока своей категории. Источник обязан лежать
внутри корня проекта (`ProjectBoundary`), сам корень снапшотов — тоже. Свободное место (байты)
проверяется до копирования (B28): нет места — явный отказ, а не половина снапшота.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from dontdo.guards.base import GuardViolation
from swarmdeck.services.path_boundary import ProjectBoundary

RULE = "B28"
SNAPSHOT_RETENTION_DAYS = 10
TRASH_RETENTION_DAYS = 7
DEFAULT_KIND = "snapshot"
RETENTION_DAYS: dict[str, int] = {
    "snapshot": SNAPSHOT_RETENTION_DAYS,
    "daily": SNAPSHOT_RETENTION_DAYS,
    "pre_operation": TRASH_RETENTION_DAYS,
    "trash": TRASH_RETENTION_DAYS,
}
META_NAME = "snapshot.json"
PAYLOAD_DIR = "payload"
_SAFE_KIND = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_-")


def retention_days(kind: str) -> int:
    """Срок жизни категории в днях: обычные снапшоты 10, транзитные/корзина 7."""
    return RETENTION_DAYS.get(kind, SNAPSHOT_RETENTION_DAYS)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _payload_bytes(payload: str | bytes | None) -> int:
    if payload is None:
        return 0
    return len(payload.encode("utf-8")) if isinstance(payload, str) else len(payload)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _parse(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def expired(created_at: datetime, kind: str, now: datetime) -> bool:
    """True, если снапшот старше срока своей категории (ровно на границе — ещё жив)."""
    return now - created_at > timedelta(days=retention_days(kind))


@dataclass(frozen=True)
class Snapshot:
    """Учётная запись снапшота: категория, время создания, путь и размер нагрузки."""

    snapshot_id: str
    kind: str
    created_at: datetime
    path: Path
    bytes: int

    @property
    def retention_days(self) -> int:
        return retention_days(self.kind)


class SnapshotStore:
    """Файловое хранилище снапшотов внутри корня проекта; без БД и без миграций."""

    def __init__(self, root: str | os.PathLike[str], *, boundary: ProjectBoundary | None = None) -> None:
        self._boundary = boundary
        raw_root = Path(root)
        if boundary is not None:
            self._root = boundary.resolve(raw_root)
        else:
            if not raw_root.is_absolute():
                raise GuardViolation(RULE, "корень снапшотов должен быть абсолютным", code="validation_error")
            self._root = raw_root
        self._root.mkdir(parents=True, exist_ok=True)

    @property
    def root(self) -> Path:
        return self._root

    def retention_days(self, kind: str) -> int:
        return retention_days(kind)

    @staticmethod
    def _check_kind(kind: str) -> str:
        if not kind or any(ch not in _SAFE_KIND for ch in kind.casefold()):
            raise GuardViolation(RULE, "недопустимое имя категории снапшота", code="validation_error")
        return kind

    def _kind_dir(self, kind: str) -> Path:
        return self._root / self._check_kind(kind)

    def create(
        self,
        *,
        kind: str = DEFAULT_KIND,
        source: str | os.PathLike[str] | None = None,
        payload: str | bytes | None = None,
        now: datetime | None = None,
        snapshot_id: str | None = None,
    ) -> Snapshot:
        """Создаёт снапшот из `source` (файл/каталог) или из `payload`; иначе — пустой маркер."""
        moment = now or _utcnow()
        kind = self._check_kind(kind)
        sid = snapshot_id or f"{moment:%Y%m%dT%H%M%S}-{secrets.token_hex(4)}"
        if any(ch not in _SAFE_KIND for ch in sid.casefold()):
            raise GuardViolation(RULE, "недопустимый идентификатор снапшота", code="validation_error")
        kind_dir = self._kind_dir(kind)
        if kind_dir.exists() and not kind_dir.is_dir():
            raise GuardViolation(RULE, "категория снапшота занята файлом", code="state_conflict")
        kind_dir.mkdir(parents=True, exist_ok=True)
        dest = kind_dir / sid
        if dest.exists() or dest.is_symlink():
            raise GuardViolation(RULE, "снапшот с таким идентификатором уже есть", code="state_conflict")

        resolved_source: Path | None = None
        if source is not None:
            resolved_source = self._boundary.resolve(source) if self._boundary is not None else Path(source)
            if not resolved_source.exists() or resolved_source.is_symlink():
                raise GuardViolation(RULE, "источник снапшота недоступен", code="not_found")

        required = self._source_bytes(resolved_source) if resolved_source is not None else _payload_bytes(payload)
        self._check_space(required)

        try:
            dest.mkdir()
            payload_dir = dest / PAYLOAD_DIR
            if resolved_source is not None:
                if resolved_source.is_dir():
                    shutil.copytree(resolved_source, payload_dir)
                else:
                    payload_dir.mkdir()
                    shutil.copy2(resolved_source, payload_dir / resolved_source.name)
            else:
                payload_dir.mkdir()
                if payload is not None:
                    data = payload.encode("utf-8") if isinstance(payload, str) else payload
                    (payload_dir / "content").write_bytes(data)
            size = self._dir_bytes(payload_dir)
            self._write_meta(dest, sid=sid, kind=kind, created_at=moment, source=resolved_source, bytes_=size)
            os.utime(dest, (moment.timestamp(), moment.timestamp()))
        except BaseException:
            shutil.rmtree(dest, ignore_errors=True)
            raise
        return Snapshot(snapshot_id=sid, kind=kind, created_at=moment, path=dest, bytes=size)

    def list(self, kind: str | None = None) -> list[Snapshot]:
        """Все снапшоты категории (или всех категорий), отсортированные по времени создания."""
        entries: list[Snapshot] = []
        kinds = [self._check_kind(kind)] if kind is not None else sorted(p.name for p in self._root.iterdir() if p.is_dir())
        for name in kinds:
            kind_dir = self._root / name
            if not kind_dir.is_dir():
                continue
            for child in kind_dir.iterdir():
                if not child.is_dir():
                    continue
                entries.append(self._record(child, kind=name))
        entries.sort(key=lambda s: (s.created_at, s.snapshot_id))
        return entries

    def prune(self, *, now: datetime | None = None) -> list[str]:
        """Удаляет снапшоты, пережившие срок своей категории; возвращает удалённые «kind/id»."""
        moment = now or _utcnow()
        removed: list[str] = []
        for entry in sorted(self._root.iterdir()):
            if not entry.is_dir():
                continue
            kind = entry.name
            for child in sorted(entry.iterdir()):
                if not child.is_dir():
                    continue
                record = self._record(child, kind=kind)
                if expired(record.created_at, kind, moment):
                    shutil.rmtree(child, ignore_errors=True)
                    removed.append(f"{kind}/{child.name}")
            if entry.is_dir() and not any(entry.iterdir()):
                entry.rmdir()
        return removed

    def sweep(self, *, now: datetime | None = None) -> list[str]:
        """Синоним `prune` в стиле соседних сервисов (quarantine.sweep, vault_keeper.sweep)."""
        return self.prune(now=now)

    def _check_space(self, required: int) -> None:
        if required <= 0:
            return
        free = shutil.disk_usage(self._root).free
        if free < required:
            raise GuardViolation(RULE, "недостаточно места для снапшота (байты)", code="resource_wait")

    @staticmethod
    def _source_bytes(source: Path) -> int:
        if source.is_dir():
            return sum(p.stat().st_size for p in source.rglob("*") if p.is_file())
        return source.stat().st_size

    @staticmethod
    def _dir_bytes(path: Path) -> int:
        return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())

    @staticmethod
    def _write_meta(dest: Path, *, sid: str, kind: str, created_at: datetime, source: Path | None, bytes_: int) -> None:
        meta = {
            "snapshot_id": sid,
            "kind": kind,
            "created_at": _iso(created_at),
            "source": source.name if source is not None else None,
            "bytes": bytes_,
        }
        tmp = dest / (META_NAME + ".tmp")
        tmp.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, dest / META_NAME)

    @staticmethod
    def _record(path: Path, *, kind: str) -> Snapshot:
        meta: dict[str, object] = {}
        meta_path = path / META_NAME
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta = loaded
            except (ValueError, OSError):
                meta = {}
        created = _parse(meta.get("created_at"))
        if created is None:
            created = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
        size = meta.get("bytes")
        return Snapshot(
            snapshot_id=str(meta.get("snapshot_id") or path.name),
            kind=kind,
            created_at=created,
            path=path,
            bytes=size if isinstance(size, int) else 0,
        )


__all__ = [
    "DEFAULT_KIND",
    "RETENTION_DAYS",
    "SNAPSHOT_RETENTION_DAYS",
    "TRASH_RETENTION_DAYS",
    "Snapshot",
    "SnapshotStore",
    "expired",
    "retention_days",
]
