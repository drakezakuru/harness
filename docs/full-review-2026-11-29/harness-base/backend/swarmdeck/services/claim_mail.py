"""Читатель apimail (catch-all *@drakezakuru.com) для конвейера авто-claim: ждёт письмо на адрес и достаёт из него
код подтверждения (4–8 цифр) или ссылку подтверждения.

Настройка (в env — пути и имена, значения секретов — только в файлах с правами 600, п. B1):

- `SWARMDECK_APIMAIL_KEY_FILE` — файл с ключом admin API, по умолчанию `/etc/swarmdeck/secrets/apimail.key`;
- `SWARMDECK_APIMAIL_AUTH_HEADER` — имя заголовка авторизации, по умолчанию `X-Admin-Key`;
- `SWARMDECK_APIMAIL_BASE` — база API, по умолчанию `https://apimail.drakezakuru.com`;
- `SWARMDECK_APIMAIL_TIMEOUT_S` — общий таймаут ожидания письма, секунды (по умолчанию 180);
- `SWARMDECK_APIMAIL_POLL_S` — интервал опроса, секунды (по умолчанию 5).

Файла ключа нет — честное «почта не настроена» (`dependency_unavailable`), процесс не падает; права файла не 600 —
`ConfigError` (настройку чинят, молча не проглатываем). Ключ никуда не логируется и не возвращается. Таймауты — на
каждый HTTP-запрос и на всё ожидание целиком.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from dontdo.guards import network as net
from dontdo.guards.base import GuardViolation
from swarmdeck.config import ConfigError, read_secret_file
from swarmdeck.wire.errors import ErrorCode, SwarmError

DEFAULT_BASE = "https://apimail.drakezakuru.com"
DEFAULT_KEY_FILE = "/etc/swarmdeck/secrets/apimail.key"
DEFAULT_AUTH_HEADER = "X-Admin-Key"
DEFAULT_TIMEOUT_S = 180.0
DEFAULT_POLL_S = 5.0
HTTP_TIMEOUT_S = 15.0  # таймаут одного HTTP-запроса к apimail
MAX_LIMIT = 50

_CODE_RE = re.compile(r"(?<!\d)(\d{4,8})(?!\d)")
_LINK_RE = re.compile(r"https?://[^\s\"'<>(){}\[\]]+")
# ссылка подтверждения узнаётся по характерным словам в адресе; случайные ссылки из письма не берём
_CONFIRM_HINTS = ("confirm", "verify", "verification", "activate", "activation", "validate", "token=", "code=")

SleepFn = Callable[[float], Any]


@dataclass(frozen=True)
class ApimailConfig:
    """Настройки читателя apimail. `key` — секрет: в логи и ответы не попадает (п. B2/B5)."""

    base: str  # без завершающего слэша
    auth_header: str
    key: str
    timeout_s: float
    poll_s: float


@dataclass(frozen=True)
class MailMessage:
    """Одно письмо из apimail, сведённое к нужному минимуму."""

    mail_id: str
    subject: str
    sender: str
    date: str
    text: str


@dataclass(frozen=True)
class MailMatch:
    """Найденное письмо с извлечённым кодом и/или ссылкой подтверждения."""

    address: str
    mail_id: str
    subject: str
    code: str | None
    link: str | None


def _env_float(env: Mapping[str, str], name: str, default: float, *, lo: float, hi: float) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name}: не число") from None
    if not lo <= value <= hi:
        raise ConfigError(f"{name}: вне диапазона {lo}..{hi}")
    return value


def load_config(env: Mapping[str, str] | None = None) -> ApimailConfig:
    """Читает настройку из окружения; файла ключа нет — `dependency_unavailable` («почта не настроена»)."""
    env = os.environ if env is None else env
    base = (env.get("SWARMDECK_APIMAIL_BASE", "").strip() or DEFAULT_BASE).rstrip("/")
    try:
        net.parse_fetch_url(base, allowed_ports=(80, 443))  # B38: без userinfo и нестандартных схем в базе API
    except GuardViolation:
        raise ConfigError("SWARMDECK_APIMAIL_BASE: недопустимый адрес") from None
    header = env.get("SWARMDECK_APIMAIL_AUTH_HEADER", "").strip() or DEFAULT_AUTH_HEADER
    if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", header):
        raise ConfigError("SWARMDECK_APIMAIL_AUTH_HEADER: недопустимое имя заголовка")
    key_file = env.get("SWARMDECK_APIMAIL_KEY_FILE", "").strip() or DEFAULT_KEY_FILE
    if not Path(key_file).is_file():
        raise SwarmError(ErrorCode.dependency_unavailable, "Почта не настроена: нет файла ключа apimail.")
    key = read_secret_file("SWARMDECK_APIMAIL_KEY_FILE", key_file).decode("utf-8").strip()
    return ApimailConfig(
        base=base,
        auth_header=header,
        key=key,
        timeout_s=_env_float(env, "SWARMDECK_APIMAIL_TIMEOUT_S", DEFAULT_TIMEOUT_S, lo=1.0, hi=3600.0),
        poll_s=_env_float(env, "SWARMDECK_APIMAIL_POLL_S", DEFAULT_POLL_S, lo=0.1, hi=300.0),
    )


def is_configured(env: Mapping[str, str] | None = None) -> bool:
    """Проверка без исключений: настроена ли почта (файл ключа на месте)."""
    env = os.environ if env is None else env
    key_file = env.get("SWARMDECK_APIMAIL_KEY_FILE", "").strip() or DEFAULT_KEY_FILE
    return Path(key_file).is_file()


def extract_code(text: str) -> str | None:
    """Первый код из 4–8 цифр, не являющийся частью более длинного числа."""
    match = _CODE_RE.search(text or "")
    return None if match is None else match.group(1)


def extract_confirm_link(text: str) -> str | None:
    """Первая ссылка с признаками подтверждения; хвостовая пунктуация отрезается."""
    for match in _LINK_RE.finditer(text or ""):
        link = match.group(0).rstrip(".,;:!?)>]}\"'")
        if any(hint in link.lower() for hint in _CONFIRM_HINTS):
            return link
    return None


def _as_messages(payload: Any) -> list[MailMessage]:
    """Терпимый разбор ответа `/admin/mails`: список писем в `mails`/`items`/`results` или сам список."""
    if isinstance(payload, dict):
        rows = payload.get("mails") or payload.get("items") or payload.get("results") or []
    elif isinstance(payload, list):
        rows = payload
    else:
        rows = []
    messages: list[MailMessage] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        text_parts = [str(row.get(key) or "") for key in ("text", "body", "html")]
        messages.append(
            MailMessage(
                mail_id=str(row.get("id") or row.get("mail_id") or row.get("uid") or ""),
                subject=str(row.get("subject") or ""),
                sender=str(row.get("from") or row.get("sender") or ""),
                date=str(row.get("date") or row.get("created_at") or row.get("received_at") or ""),
                text="\n".join(part for part in text_parts if part),
            )
        )
    return messages


def _parse_date(raw: str) -> datetime | None:
    """Дата письма для фильтра `since`; нечитаемая дата не отбраковывает письмо."""
    value = (raw or "").strip()
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _match_message(message: MailMessage, address: str) -> MailMatch | None:
    text = "\n".join((message.subject, message.text))
    code = extract_code(text)
    link = extract_confirm_link(text)
    if code is None and link is None:
        return None
    return MailMatch(address=address, mail_id=message.mail_id, subject=message.subject, code=code, link=link)


async def fetch_messages(
    cfg: ApimailConfig,
    address: str,
    *,
    limit: int = 20,
    offset: int = 0,
    client: httpx.AsyncClient | None = None,
) -> list[MailMessage]:
    """Одна страница писем адреса через admin endpoint; адрес уходит только в query своего API."""
    if not 1 <= limit <= MAX_LIMIT:
        raise SwarmError(ErrorCode.validation_error)
    own = client is None
    http = client or httpx.AsyncClient(timeout=httpx.Timeout(HTTP_TIMEOUT_S))
    try:
        response = await http.get(
            f"{cfg.base}/admin/mails",
            params={"address": address, "limit": limit, "offset": offset},
            headers={cfg.auth_header: cfg.key},
        )
        if response.status_code != 200:
            raise SwarmError(ErrorCode.dependency_unavailable, f"apimail ответил {response.status_code}")
        try:
            payload = response.json()
        except ValueError:
            raise SwarmError(ErrorCode.dependency_unavailable, "apimail вернул не-JSON") from None
        return _as_messages(payload)
    except httpx.HTTPError:
        raise SwarmError(ErrorCode.dependency_unavailable, "apimail недоступен") from None
    finally:
        if own:
            await http.aclose()


async def wait_code(
    address: str,
    *,
    cfg: ApimailConfig | None = None,
    timeout_s: float | None = None,
    interval_s: float | None = None,
    since: datetime | None = None,
    limit: int = 20,
    client: httpx.AsyncClient | None = None,
    sleep: SleepFn = asyncio.sleep,
) -> MailMatch:
    """Ждёт письмо с кодом/ссылкой для `address`, опрашивая apimail до таймаута.

    `since` — не брать письма старше этого момента (когда дата читается). Таймаут — честная ошибка
    `resource_wait`, а не молчаливый пустой ответ.
    """
    cfg = cfg or load_config()
    timeout = cfg.timeout_s if timeout_s is None else float(timeout_s)
    interval = cfg.poll_s if interval_s is None else float(interval_s)
    if timeout <= 0 or interval <= 0:
        raise SwarmError(ErrorCode.validation_error)
    deadline = time.monotonic() + timeout
    while True:
        messages = await fetch_messages(cfg, address, limit=limit, client=client)
        for message in messages:
            if since is not None:
                when = _parse_date(message.date)
                if when is not None and when < since:
                    continue
            match = _match_message(message, address)
            if match is not None:
                return match
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SwarmError(ErrorCode.resource_wait, f"письмо для адреса не пришло за {int(timeout)} с")
        await sleep(min(interval, remaining))
