"""Безопасные заголовки для выдачи файлов недоверенного содержимого."""

from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path
from urllib.parse import quote

from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import find_in_text

_UNSAFE_INLINE_TYPES = frozenset({"text/html", "image/svg+xml", "text/markdown"})
_KNOWN_TYPES = frozenset(
    {
        "application/json",
        "application/octet-stream",
        "application/pdf",
        "image/jpeg",
        "image/png",
        "image/svg+xml",
        "text/html",
        "text/markdown",
        "text/plain",
    }
)


def sync_path_allowed(root, relative, *, session_dir, key_files=(), exclusions=()) -> bool:
    """Cfg-aware lexical boundary for the entire sync union; never inspect keys.

    Callers supply the existing sync exclusions, so this does not weaken or fork
    their policy. Missing remote additions are checked just like existing files.
    """
    rel = Path(relative)
    if rel.is_absolute() or not rel.parts or ".." in rel.parts:
        return False
    if any(fnmatch.fnmatchcase(part.lower(), pattern)
           for part in rel.parts for pattern in exclusions):
        return False
    candidate = Path(os.path.abspath(root)) / rel
    session = Path(os.path.abspath(session_dir))
    if candidate == session or session in candidate.parents:
        return False
    return all(candidate != Path(os.path.abspath(key)) for key in key_files if key)


def download_headers(filename: str, media_type: str) -> dict[str, str]:
    """Возвращает политику скачивания без I/O."""
    if find_in_text(filename):
        raise GuardViolation("B7", "имя файла содержит секретоподобные данные", code="validation_error")
    safe_name = filename.rsplit("/", 1)[-1]
    safe_name = "".join(char for char in safe_name if char.isprintable() and char not in {'"', "\\"})
    if not safe_name:
        safe_name = "download"
    fallback = re.sub(r"[^A-Za-z0-9._-]", "_", safe_name)[:120] or "download"
    encoded = quote(safe_name, safe="")
    content_type = media_type if media_type in _KNOWN_TYPES else "text/plain; charset=utf-8"
    if media_type in _UNSAFE_INLINE_TYPES or media_type not in _KNOWN_TYPES:
        content_type = "text/plain; charset=utf-8"
    return {
        "Content-Type": content_type,
        "Content-Disposition": f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Cache-Control": "no-store",
    }
