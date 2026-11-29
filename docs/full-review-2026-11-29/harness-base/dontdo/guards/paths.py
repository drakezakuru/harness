"""Безопасные имена и descriptor-relative доступ к защищённым корням."""

from __future__ import annotations

import os
import stat
import unicodedata

from dontdo.guards.base import GuardViolation

MAX_RELATIVE_NAME_BYTES = 1024
MAX_COMPONENT_BYTES = 255


def safe_relative_name(name: str) -> str:
    """Проверяет относительное POSIX-имя без неоднозначной Unicode-нормализации."""
    if not isinstance(name, str) or not name or "\x00" in name:
        raise GuardViolation("B10", "имя файла должно быть безопасным относительным путём")
    try:
        encoded = name.encode("utf-8", errors="strict")
    except UnicodeError as exc:
        raise GuardViolation("B10", "имя файла должно быть безопасным относительным путём") from exc
    if len(encoded) > MAX_RELATIVE_NAME_BYTES or name.startswith(("/", "\\")) or "\\" in name:
        raise GuardViolation("B10", "имя файла должно быть безопасным относительным путём")
    if name != unicodedata.normalize("NFC", name) or name != unicodedata.normalize("NFKC", name):
        raise GuardViolation("B10", "имя файла должно быть безопасным относительным путём")
    if ":" in name:
        raise GuardViolation("B10", "имя файла должно быть безопасным относительным путём")

    parts = name.split("/")
    if any(not part or part in {".", ".."} or len(part.encode("utf-8")) > MAX_COMPONENT_BYTES for part in parts):
        raise GuardViolation("B10", "имя файла должно быть безопасным относительным путём")
    if any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in name):
        raise GuardViolation("B10", "имя файла должно быть безопасным относительным путём")
    return name


def open_parent_at(root_fd: int, relative_name: str) -> tuple[int, str]:
    """Открывает родительский каталог через dirfd и возвращает его FD с basename."""
    parts = safe_relative_name(relative_name).split("/")
    root_stat = os.fstat(root_fd)
    if not stat.S_ISDIR(root_stat.st_mode):
        raise GuardViolation("B10", "защищённый корень недоступен")

    path_flag = getattr(os, "O_PATH", None)
    if path_flag is None:
        raise GuardViolation("B10", "безопасное открытие каталога не поддерживается")

    current_fd = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            next_fd = os.open(
                part,
                path_flag | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=current_fd,
            )
            opened = os.fstat(next_fd)
            if not stat.S_ISDIR(opened.st_mode):
                os.close(next_fd)
                raise GuardViolation("B10", "путь выходит за защищённый корень")
            os.close(current_fd)
            current_fd = next_fd
        return current_fd, parts[-1]
    except OSError as exc:
        os.close(current_fd)
        raise GuardViolation("B10", "путь не является обычным объектом внутри корня") from exc
    except BaseException:
        os.close(current_fd)
        raise


def open_regular_file(root_fd: int, relative_name: str, *, flags: int = os.O_RDONLY) -> int:
    """Открывает обычный файл без следования ссылкам и проверяет его после open."""
    parent_fd, basename = open_parent_at(root_fd, relative_name)
    try:
        file_fd = os.open(
            basename,
            flags | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
            dir_fd=parent_fd,
        )
    except OSError as exc:
        raise GuardViolation("B10", "путь не является обычным объектом внутри корня") from exc
    finally:
        os.close(parent_fd)

    opened = os.fstat(file_fd)
    if not stat.S_ISREG(opened.st_mode):
        os.close(file_fd)
        raise GuardViolation("B10", "путь не является обычным объектом внутри корня")
    return file_fd
