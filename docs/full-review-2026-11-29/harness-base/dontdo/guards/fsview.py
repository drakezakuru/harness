"""B1/B2/B10: просмотр папок VPS только на чтение — секретные имена скрыты, корни не пересекают секреты.

Имена с секретами (`.env*`, `*.key`, `*.pem`, `*.session`, `id_*`, `*secret*`, …) и внутренности `.git`
не показываются в списках и не читаются. Сами пути проверяет `paths.py`.
"""

from __future__ import annotations

import fnmatch
import os

from dontdo.guards.base import GuardViolation

_SECRET_PATTERNS = (
    ".env*", "*.env", "*.session", "*.session-journal", "*.key", "*.pem", "*.p12", "*.pfx", "*.dsn",
    "id_*", "*secret*", "*password*", "*passwd*", "*token*", "*credential*", ".netrc", ".pgpass",
    ".npmrc", ".pypirc", "*.kdbx",
)
_HIDDEN_DIRS = frozenset({".git"})
# Корень не может лежать внутри каталога секретов или содержать его.
_FORBIDDEN_TREE = "/etc/swarmdeck"


def is_secret_name(name: str) -> bool:
    """Одно имя (компонент пути): секретное или служебное — скрывать и не читать."""
    lowered = name.casefold()
    if lowered in _HIDDEN_DIRS:
        return True
    return any(fnmatch.fnmatchcase(lowered, pattern) for pattern in _SECRET_PATTERNS)


def assert_visible_path(relative: str) -> None:
    """Отказ, если любой компонент относительного пути секретный."""
    if any(is_secret_name(part) for part in relative.split("/") if part):
        raise GuardViolation("B2", "путь скрыт: секретное имя", code="forbidden")


def assert_root_allowed(path: str) -> None:
    """Корень (после realpath) не пересекается с каталогом секретов службы."""
    real = os.path.realpath(path)
    forbidden = os.path.realpath(_FORBIDDEN_TREE)
    if real == forbidden or real.startswith(forbidden + os.sep) or forbidden.startswith(real.rstrip(os.sep) + os.sep) or real == os.sep:
        raise GuardViolation("B1", "корень пересекает каталог секретов", code="validation_error")
