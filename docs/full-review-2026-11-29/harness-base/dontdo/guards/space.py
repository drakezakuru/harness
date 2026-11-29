"""B28: мутация и копирование — только при достаточном месте (bytes И inodes), проверка ДО начала."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from dontdo.guards.base import GuardViolation


@dataclass(frozen=True)
class FsStat:
    free_bytes: int
    free_inodes: int
    # Некоторые ФС (оверлеи, сетевые тома) не ведут таблицу inode и сообщают files=0: тогда проверка
    # inode неприменима. Байты проверяются всегда.
    inodes_tracked: bool = True


def statvfs(path: str | os.PathLike[str]) -> FsStat:
    st = os.statvfs(path)
    return FsStat(
        free_bytes=st.f_bavail * st.f_frsize, free_inodes=st.f_favail, inodes_tracked=st.f_files > 0
    )


def require_free_space(
    path: str | os.PathLike[str],
    *,
    need_bytes: int,
    need_inodes: int = 1,
    reserve_bytes: int = 0,
    stat: Callable[[str | os.PathLike[str]], FsStat] = statvfs,
) -> None:
    """Отказ до записи, если не хватает байт или inode (с запасом `reserve_bytes`)."""
    existing = Path(path)
    while not existing.exists() and existing != existing.parent:
        existing = existing.parent
    free = stat(existing)
    short_inodes = free.inodes_tracked and free.free_inodes < need_inodes
    if free.free_bytes < need_bytes + reserve_bytes or short_inodes:
        raise GuardViolation(
            "B28",
            "недостаточно места (байт или inode) для безопасной записи",
            code="resource_wait",
        )
