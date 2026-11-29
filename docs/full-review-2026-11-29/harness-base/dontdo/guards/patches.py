"""Граница приёма патча агента: что патч может трогать и что в нём быть не должно (→ п. B7, B10, B17, B41)."""

from __future__ import annotations

import re
from collections.abc import Sequence

from dontdo.guards.base import GuardViolation
from dontdo.guards.paths import safe_relative_name
from dontdo.guards.secrets import assert_no_secrets

MAX_DIFF_BYTES = 200 * 1024  # конверт команды ограничен 256 КиБ (`api/commanding.py`)
MAX_FILES = 200
_PROTECTED_PREFIXES = (".git/", "dontdo/", ".freebuff/", ".hoplite/", ".github/")
_PROTECTED_NAMES = frozenset({"AGENTS.md", ".env", ".session"})
_PROTECTED_SUFFIXES = (".key", ".pem", ".p12", ".session")
_PROTECTED_BASE = re.compile(r"^(\.env(\..*)?|id_(rsa|ed25519|ecdsa)(\.pub)?)$")


def assert_patch_allowed(diff: str, paths: Sequence[str]) -> None:
    """Патч читается человеком и не несёт секретов; правит только обычные файлы проекта, не охрану и не секреты."""
    if not isinstance(diff, str) or not diff.strip() or "\x00" in diff:
        raise GuardViolation("B10", "патч пуст или не текст")
    if len(diff.encode("utf-8", errors="replace")) > MAX_DIFF_BYTES:
        raise GuardViolation("B10", "патч слишком большой", code="payload_too_large")
    if not paths or len(paths) > MAX_FILES:
        raise GuardViolation("B10", "в патче нет файлов или их слишком много")
    for path in paths:
        safe_relative_name(path)
        base = path.rsplit("/", 1)[-1]
        if (
            path in _PROTECTED_NAMES
            or path.startswith(_PROTECTED_PREFIXES)
            or base in _PROTECTED_NAMES
            or _PROTECTED_BASE.match(base)
            or path.endswith(_PROTECTED_SUFFIXES)
        ):
            raise GuardViolation("B17", "патч не может менять охрану, инструкции, секреты и служебные файлы")
    assert_no_secrets(diff, rule="B7")
