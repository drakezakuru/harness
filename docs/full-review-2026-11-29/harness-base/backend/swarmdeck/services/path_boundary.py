"""L1-3B: граница папки проекта — на уровне кода, а не просьбы в промпте.

Любое обращение агента к пути проходит через `ProjectBoundary.resolve`: путь приводится к
реальному (symlink-безопасно) и обязан лежать внутри корня проекта. Выход за корень — через
`..`, абсолютный путь мимо корня или симлинк наружу — отвергается `GuardViolation` с кодом
`forbidden`, и операция не выполняется. Границы путей — гигиена инфраструктуры (B10): общее
согласие владельца или включённый авто-режим их не снимают (B31).

Модуль намеренно не печатает сам путь в тексте отказа: цель может указывать на хранилище
секретов, а «значение» чужого пути в логах недопустимо (B2). Отказ безопасен и без него.
"""

from __future__ import annotations

import os
from pathlib import Path

from dontdo.guards.base import GuardViolation

RULE = "B10"
_NUL = "\x00"


def _real(path: Path) -> Path:
    """Реальный путь без следования «наружу» незаметно: битая ссылка/петля — явный отказ."""
    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError) as exc:  # сломаный symlink или петля
        raise GuardViolation(RULE, "путь не разрешается (symlink-петля или недоступен)", code="forbidden") from exc


class ProjectBoundary:
    """Корень проекта, за который агент выходить не вправе."""

    def __init__(self, root: str | os.PathLike[str], *, label: str = "project") -> None:
        text = os.fspath(root)
        if not isinstance(text, str) or not text.strip():
            raise GuardViolation(RULE, "корень проекта не задан", code="validation_error")
        self._root = _real(Path(text))
        self.label = label

    @property
    def root(self) -> Path:
        return self._root

    def contains(self, candidate: str | os.PathLike[str]) -> bool:
        """True, если путь после resolve лежит внутри корня (сам корень тоже). Некорректный путь — False."""
        try:
            resolved = self._resolve(candidate)
        except GuardViolation:
            return False
        return resolved == self._root or resolved.is_relative_to(self._root)

    def resolve(self, candidate: str | os.PathLike[str]) -> Path:
        """Реальный путь внутри корня или отказ. Относительный путь отсчитывается от корня."""
        resolved = self._resolve(candidate)
        if resolved != self._root and not resolved.is_relative_to(self._root):
            raise GuardViolation(RULE, "выход за корень проекта запрещён", code="forbidden")
        return resolved

    def relative(self, candidate: str | os.PathLike[str]) -> str:
        """Путь относительно корня в POSIX-виде («.» для самого корня). Вне корня — отказ."""
        rel = self.resolve(candidate).relative_to(self._root)
        text = rel.as_posix()
        return "." if text == "" else text

    def _resolve(self, candidate: str | os.PathLike[str]) -> Path:
        text = os.fspath(candidate)
        if isinstance(text, bytes):
            raise GuardViolation(RULE, "путь должен быть строкой", code="validation_error")
        if not text.strip():
            raise GuardViolation(RULE, "пустой путь", code="validation_error")
        if _NUL in text:
            raise GuardViolation(RULE, "в пути недопустимый символ", code="validation_error")
        raw = Path(text)
        if not raw.is_absolute():
            raw = self._root / raw
        return _real(raw)


def boundary_for(root: str | os.PathLike[str], *, label: str = "project") -> ProjectBoundary:
    return ProjectBoundary(root, label=label)


def assert_within(root: str | os.PathLike[str], candidate: str | os.PathLike[str]) -> Path:
    """Точка входа для сервисов: путь внутри корня проекта или отказ (без создания объекта)."""
    return ProjectBoundary(root).resolve(candidate)


def is_within(root: str | os.PathLike[str], candidate: str | os.PathLike[str]) -> bool:
    """Мягкая проверка без исключения — для фильтров и предпросмотра."""
    try:
        return ProjectBoundary(root).contains(candidate)
    except GuardViolation:
        return False


__all__ = ["ProjectBoundary", "assert_within", "boundary_for", "is_within"]
