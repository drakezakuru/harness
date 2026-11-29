"""B1/B2/B5/B6/B7: секреты не попадают в git, ленту, журналы и ответы; распознанное вырезается.

Только синтетические образцы в тестах (собираются на лету, чтобы сам репозиторий не срабатывал).
"""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote

from dontdo.guards.base import GuardViolation

REDACTED = "…redacted…"

_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("llm_key", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_\-]{20,}")),
    # форматы провайдеров, которые добывает keyscan (F-04 ревью 2026-10-17)
    ("groq_key", re.compile(r"\bgsk_[A-Za-z0-9]{40,}")),
    ("nvidia_key", re.compile(r"\bnvapi-[A-Za-z0-9_\-]{30,}")),
    ("google_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("hf_key", re.compile(r"\bhf_[A-Za-z0-9]{30,}")),
    ("xai_key", re.compile(r"\bxai-[A-Za-z0-9_\-]{30,}")),
    ("pplx_key", re.compile(r"\bpplx-[a-f0-9]{40,}")),
    ("replicate_key", re.compile(r"\br8_[A-Za-z0-9]{30,}")),
    ("cohere_key", re.compile(r"\bco\.[A-Za-z0-9]{35,}")),
    ("openrouter_key", re.compile(r"\bsk-or-v1-[a-f0-9]{60,}")),
    ("cerebras_key", re.compile(r"\bcsk-[A-Za-z0-9]{40,}")),
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}")),
    ("slack_token", re.compile(r"\bxox[abpr]-[A-Za-z0-9\-]{10,}")),
    ("telegram_bot_token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_\-]{35}\b")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("bearer", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{20,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}")),
    (
        "assigned_secret",
        re.compile(
            r"(?i)(?<![A-Za-z0-9])(?:api[_-]?key|secret|token|password|passwd)\b\s*[:=]\s*[\"']?[A-Za-z0-9_\-/+=]{16,}"
        ),
    ),
    # Пара «ящик + пароль» из свода парсеров (`what_free` почты).
    # Не считаем паролем: путь после двоеточия (`git@github.com:user/repo`,
    # `worker@node:/srv/...`), порт из 1–5 цифр и значение без цифр или без
    # букв (метод API, версия, плейсхолдер). Реальный пароль — буквы+цифры.
    (
        "email_password",
        re.compile(
            r"(?<![A-Za-z0-9._%+\-])(?!git@)"
            r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"
            r"\s*[:;]\s*(?![^\s]*/)(?![0-9]{1,5}(?![0-9A-Za-z]))"
            r"(?=[^\s]*[0-9])(?=[^\s]*[A-Za-z])\S{4,}"
        ),
    ),
    # «пароль: …» — кириллица после двоеточия почти всегда проза, а не значение
    ("password_word", re.compile(r"(?i)пароль\s*[:=]\s*(?!\S*[А-Яа-яЁё«»])\S{4,}")),
)

SENSITIVE_KEYS = frozenset(
    {
        "password", "passwd", "secret", "client_secret", "api_key", "apikey", "access_token",
        "refresh_token", "authorization", "cookie", "set-cookie", "private_key", "bot_token",
        "session_string",
    }
)


@dataclass(frozen=True)
class Finding:
    kind: str
    path: str


# Шаблоны те же; нормализация лишь снимает маскировку: невидимые символы, %-кодирование, base64.
_INVISIBLE = re.compile("[\u00ad\u034f\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")
_B64_TOKEN = re.compile(r"[A-Za-z0-9+/_\-]{24,4096}={0,2}")


def _match_kinds(text: str) -> list[str]:
    return [kind for kind, pattern in _PATTERNS if pattern.search(text)]


def _decode_b64(token: str) -> str | None:
    raw = token.rstrip("=").replace("-", "+").replace("_", "/")
    try:
        return base64.b64decode(raw + "=" * (-len(raw) % 4), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None


def _b64_hides_secret(token: str) -> bool:
    decoded = _decode_b64(token)
    return decoded is not None and bool(_match_kinds(decoded))


def _unmasked(text: str) -> str:
    text = _INVISIBLE.sub("", text)
    if "%" in text:
        for _ in range(2):
            unquoted = unquote(text)
            if unquoted == text:
                break
            text = unquoted
    return text


def find_in_text(text: str) -> list[str]:
    kinds = _match_kinds(text)
    plain = _unmasked(text)
    if plain != text:
        kinds += [k for k in _match_kinds(plain) if k not in kinds]
    if len(text) >= 24 and any(_b64_hides_secret(m.group()) for m in _B64_TOKEN.finditer(plain)):
        kinds.append("encoded_secret")
    return kinds


def redact_text(text: str) -> tuple[str, list[str]]:
    kinds: list[str] = []
    plain = _unmasked(text)
    if plain != text and _match_kinds(plain):
        text = plain  # ключ был замаскирован: отдаём снятую версию, уже без маскировки
    if len(text) >= 24:
        hidden = False

        def _hide(match: re.Match[str]) -> str:
            nonlocal hidden
            if _b64_hides_secret(match.group()):
                hidden = True
                return REDACTED
            return match.group()

        text = _B64_TOKEN.sub(_hide, text)
        if hidden:
            kinds.append("encoded_secret")
    for kind, pattern in _PATTERNS:
        text, n = pattern.subn(REDACTED, text)
        if n:
            kinds.append(kind)
    return text, kinds


def scan_json(obj: Any, path: str = "$") -> list[Finding]:
    """Ищет секреты в значениях и по именам чувствительных ключей. Значения не возвращаются."""
    found: list[Finding] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            sub = f"{path}.{key}"
            if (
                isinstance(key, str)
                and key.lower() in SENSITIVE_KEYS
                and isinstance(value, str)
                and value
                and value != REDACTED
            ):
                found.append(Finding("sensitive_key", sub))
            else:
                found.extend(scan_json(value, sub))
    elif isinstance(obj, (list, tuple)):
        for i, item in enumerate(obj):
            found.extend(scan_json(item, f"{path}[{i}]"))
    elif isinstance(obj, str):
        found.extend(Finding(kind, path) for kind in find_in_text(obj))
    return found


def assert_no_secrets(obj: Any, *, rule: str = "B7") -> None:
    """Секрет в payload ленты/журнала/ответа отклоняется целиком (вырезание — решение вызывающего)."""
    findings = scan_json(obj)
    if findings:
        where = ", ".join(sorted({f"{f.kind}@{f.path}" for f in findings})[:5])
        raise GuardViolation(rule, f"в данных найден секрет ({where})", code="validation_error")


def scan_lines(lines: Iterable[str]) -> list[tuple[int, str]]:
    """Построчный поиск для проверки файлов репозитория: (номер строки, тип)."""
    hits: list[tuple[int, str]] = []
    for number, line in enumerate(lines, 1):
        hits.extend((number, kind) for kind in find_in_text(line))
    return hits
