"""B27/B28: откат только по allowlist и после проверки ёмкости."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Iterable
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from dontdo.guards.base import GuardViolation

StatVfs = Callable[[str | bytes | os.PathLike[str] | os.PathLike[bytes]], Any]


def assert_allowed_paths(root: Path, paths: Iterable[str], allowlist: Iterable[str]) -> tuple[str, ...]:
    """Разрешает только явные относительные пути агента без traversal и symlink."""
    allowed = frozenset(allowlist)
    root_path = Path(root)
    try:
        root_real = root_path.resolve(strict=True)
        if root_path.is_symlink() or not root_real.is_dir():
            raise ValueError
    except (OSError, ValueError):
        raise GuardViolation("B27", "Каталог агента недоступен.") from None

    normalized: list[str] = []
    for value in paths:
        if not value or "\x00" in value or "\\" in value:
            raise GuardViolation("B27", "Путь вне разрешённого каталога.")
        relative = PurePosixPath(value)
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or not relative.parts
            or relative.as_posix() != value
            or value not in allowed
        ):
            raise GuardViolation("B27", "Путь вне разрешённого каталога.")

        candidate = root_path
        for part in relative.parts:
            candidate = candidate / part
            try:
                info = candidate.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                raise GuardViolation("B27", "Путь вне разрешённого каталога.") from None
            if stat.S_ISLNK(info.st_mode):
                raise GuardViolation("B27", "Символьные ссылки запрещены.")
        try:
            candidate_real = candidate.resolve(strict=False)
            if os.path.commonpath((str(root_real), str(candidate_real))) != str(root_real):
                raise ValueError
        except (OSError, ValueError):
            raise GuardViolation("B27", "Путь вне разрешённого каталога.") from None
        normalized.append(value)

    if len(normalized) != len(set(normalized)):
        raise GuardViolation("B27", "Список путей содержит дубликаты.", code="validation_error")
    return tuple(normalized)


def assert_snapshot_path(path: Path, *, kind: Literal["directory", "file"]) -> None:
    """Не допускает symlink-компоненты и traversal в дереве снимка."""
    requested = Path(path)
    if ".." in requested.parts or "\x00" in str(requested):
        raise GuardViolation("B27", "Путь снимка недопустим.")
    candidate = Path(os.path.abspath(requested))
    current = Path(candidate.anchor)
    for part in candidate.parts[1:]:
        current /= part
        try:
            info = current.lstat()
        except OSError:
            raise GuardViolation("B27", "Путь снимка недоступен.") from None
        if stat.S_ISLNK(info.st_mode):
            raise GuardViolation("B27", "Символьные ссылки в снимках запрещены.")
    info = candidate.lstat()
    valid = stat.S_ISDIR(info.st_mode) if kind == "directory" else stat.S_ISREG(info.st_mode)
    if not valid:
        raise GuardViolation("B27", "Тип пути снимка некорректен.")


def assert_free_space(
    path: Path,
    *,
    required_bytes: int,
    required_inodes: int,
    statvfs: StatVfs | None = None,
) -> None:
    """Fail-closed проверка доступных bytes и inodes до файловой мутации."""
    if required_bytes < 0 or required_inodes < 0:
        raise GuardViolation("B28", "Оценка места некорректна.", code="validation_error")
    try:
        info = (statvfs or os.statvfs)(path)
    except OSError:
        raise GuardViolation("B28", "Не удалось проверить свободное место.", code="resource_wait") from None
    free_bytes = info.f_bavail * info.f_frsize
    free_inodes = info.f_favail
    if free_bytes < required_bytes or free_inodes < required_inodes:
        raise GuardViolation("B28", "Недостаточно свободного места для отката.", code="resource_wait")


def assert_honest_receipt(
    *, state: str, skipped_domains: Iterable[object], unreverted_effect_ids: Iterable[object]
) -> None:
    """Нельзя выдавать partial или неотменённый эффект за полный revert."""
    if state == "reverted" and (tuple(skipped_domains) or tuple(unreverted_effect_ids)):
        raise GuardViolation("B27", "Частичный откат нельзя считать успешным.")
