"""B1/B2/B10: границы чтения всего хоста для роя (волна 5).

План МАСТЕР-РОЙ разрешает рою читать весь хост, но не секреты и не историю git.
Здесь — единственный список запрещённых абсолютных путей и имён; `services/roy_files.py`
вызывает эти проверки до любого обращения к `services/fsview.py`.

Запрещено:
- системные каталоги: `/etc`, `/root`, `/proc`, `/sys`, `/dev`, `/boot`;
- каталог секретов службы: `/srv/swarmdeck/secrets`, `/run/secrets`;
- точные имена секретов и `.git` (широкий `is_secret_name` остаётся правилом fsview по умолчанию);
- cookie/профили браузеров: `Cookies`, `Login Data`, `Local State`, каталоги Chrome/Chromium/Firefox.

Правило то же, что у остальных границ: проверка возвращает нормализованный абсолютный путь
или бросает `GuardViolation`. Значения секретов здесь не читаются и не логируются.
"""

from __future__ import annotations

import fnmatch
import posixpath

from dontdo.guards.base import GuardViolation

FORBIDDEN_PREFIXES: tuple[str, ...] = (
    "/etc",
    "/root",
    "/proc",
    "/sys",
    "/dev",
    "/boot",
    "/srv/swarmdeck/secrets",
    "/run/secrets",
)

# Для чтения всего хоста широкие шаблоны `*secret*`/`*token*` скрывали бы обычный код
# (`services/token_stats.py`, `dontdo/guards/secrets.py`). Здесь — точные имена секретов,
# которые нельзя ни читать, ни править; остальные правила B1/B2 остаются в fsview.
_SENSITIVE_PATTERNS: tuple[str, ...] = (
    ".env*",
    "*.env",
    "*.session",
    "*.session-journal",
    "*.key",
    "*.pem",
    "*.p12",
    "*.pfx",
    "*.dsn",
    "id_rsa*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    ".netrc",
    ".pgpass",
    ".npmrc",
    ".pypirc",
    "*.kdbx",
)

# Cookie-файлы и профили браузеров: имена сравниваются в casefold без пробелов.
_FORBIDDEN_BROWSER_NAMES: frozenset[str] = frozenset(
    {
        "cookies",
        "cookies.sqlite",
        "cookies-journal",
        "cookies-wal",
        "logindata",
        "webdata",
        "localstate",
        "networkpersistentstate",
        "sessionstorage",
        "localstorage",
        "indexeddb",
    }
)

# Каталоги профилей: достаточно любого компонента пути.
_BROWSER_DIRS: frozenset[str] = frozenset(
    {
        ".mozilla",
        ".config/google-chrome",
        ".config/chromium",
        ".config/microsoft-edge",
        "google-chrome",
        "chromium",
        "chromium-browser",
        "microsoft-edge",
        "firefox",
        "browser-profiles",
        "browser_profiles",
    }
)


def normalize_absolute(path: str) -> str:
    """Нормализованный абсолютный POSIX-путь; `..` раскрывается до проверки запретов."""
    if not isinstance(path, str) or not path or "\x00" in path:
        raise GuardViolation("B10", "путь должен быть абсолютным", code="validation_error")
    if not path.startswith("/"):
        raise GuardViolation("B10", "путь должен быть абсолютным", code="validation_error")
    normalized = posixpath.normpath(path)
    if not normalized.startswith("/"):
        raise GuardViolation("B10", "путь должен быть абсолютным", code="validation_error")
    return normalized


def _under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def is_sensitive_name(name: str) -> bool:
    """Точное секретное имя: `.env*`, ключи, сессии, `.git`; обычный код не скрывается."""
    lowered = name.casefold()
    if lowered == ".git":
        return True
    return any(fnmatch.fnmatchcase(lowered, pattern) for pattern in _SENSITIVE_PATTERNS)


def assert_roy_editable(relative: str) -> str:
    """Путь для правки в копии: без `.git`, секретных файлов и cookie/браузерных профилей."""
    if not isinstance(relative, str):
        raise GuardViolation("B10", "некорректный путь", code="validation_error")
    parts = [part for part in relative.split("/") if part]
    if not parts or any(part in {".", ".."} for part in parts):
        raise GuardViolation("B10", "некорректный путь", code="validation_error")
    if any(is_sensitive_name(part) for part in parts):
        raise GuardViolation("B2", "секретный файл править нельзя", code="forbidden")
    if is_browser_secret(relative):
        raise GuardViolation("B2", "cookie или профиль браузера править нельзя", code="forbidden")
    return relative


def is_browser_secret(path: str) -> bool:
    """Cookie/профиль браузера: имя файла или известный каталог в любом компоненте пути."""
    lowered = path.casefold()
    components = [part for part in lowered.split("/") if part]
    for part in components:
        if part.replace(" ", "") in _FORBIDDEN_BROWSER_NAMES:
            return True
    for marker in _BROWSER_DIRS:
        if ("/" + marker + "/") in ("/" + lowered.strip("/") + "/"):
            return True
        if lowered.endswith("/" + marker):
            return True
    return False


def is_forbidden_path(path: str) -> bool:
    """Полная проверка без исключения: True — путь читать нельзя."""
    try:
        normalized = normalize_absolute(path)
    except GuardViolation:
        return True
    if any(_under(normalized, prefix) for prefix in FORBIDDEN_PREFIXES):
        return True
    components = [part for part in normalized.split("/") if part]
    if any(is_sensitive_name(part) for part in components):
        return True
    return is_browser_secret(normalized)


def assert_roy_readable(path: str) -> str:
    """Возвращает нормализованный путь или бросает GuardViolation (B2/B10)."""
    normalized = normalize_absolute(path)
    if any(_under(normalized, prefix) for prefix in FORBIDDEN_PREFIXES):
        raise GuardViolation("B10", "системный путь закрыт", code="forbidden")
    if any(is_sensitive_name(part) for part in normalized.split("/") if part):
        raise GuardViolation("B2", "путь скрыт: секретное имя", code="forbidden")
    if is_browser_secret(normalized):
        raise GuardViolation("B2", "путь скрыт: cookie или профиль браузера", code="forbidden")
    return normalized