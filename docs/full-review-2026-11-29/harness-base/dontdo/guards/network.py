"""B38: обычный fetch не достигает внутренних адресов. Политика URL и IP без обращения к сети.

Решение «пускать/не пускать» принимает только этот модуль; транспорт лишь исполняет его вердикт.
Неопределённость (DNS-ошибка, пустой набор, нечитаемый адрес) — отказ, не fallback во внутреннюю сеть.
"""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from urllib.parse import SplitResult, urlsplit

from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import redact_text

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

DEFAULT_PORTS = {"http": 80, "https": 443}
MAX_URL_LENGTH = 2048
SENSITIVE_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})

# Адреса метаданных облаков, которые не всегда попадают в «служебные» диапазоны.
_METADATA = frozenset(
    ipaddress.ip_address(a)
    for a in ("169.254.169.254", "169.254.170.2", "100.100.100.200", "fd00:ec2::254")
)
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_SIX_TO_FOUR = ipaddress.ip_network("2002::/16")
_TEREDO = ipaddress.ip_network("2001::/32")
_AMBIGUOUS_HOST = re.compile(r"[0-9a-fA-FxX.]+")
_BAD_URL_CHARS = re.compile(r"[\x00-\x20\x7f\\]")


def deny(reason: str) -> GuardViolation:
    return GuardViolation("B38", f"адрес назначения не разрешён ({reason})", code="forbidden")


@dataclass(frozen=True)
class FetchTarget:
    scheme: str
    host: str  # ASCII/punycode в нижнем регистре; IPv6 без скобок
    port: int
    path_query: str
    is_ip_literal: bool

    @property
    def origin(self) -> tuple[str, str, int]:
        return (self.scheme, self.host, self.port)


def _embedded_ipv4(ip: IPAddress) -> ipaddress.IPv4Address | None:
    if ip.version != 6:
        return None
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    packed = ip.packed
    if ip in _NAT64:
        return ipaddress.IPv4Address(packed[-4:])
    if ip in _SIX_TO_FOUR:
        return ipaddress.IPv4Address(packed[2:6])
    if ip in _TEREDO:
        return ipaddress.IPv4Address(bytes(b ^ 0xFF for b in packed[-4:]))
    if packed[:12] == bytes(12) and packed[12:] not in (bytes(4), b"\x00\x00\x00\x01"):
        return ipaddress.IPv4Address(packed[12:])  # устаревший IPv4-compatible ::a.b.c.d
    return None


def _reason(ip: IPAddress) -> str | None:
    if ip in _METADATA:
        return "metadata"
    for name in ("loopback", "unspecified", "link_local", "multicast", "private", "reserved"):
        if getattr(ip, f"is_{name}"):
            return name
    return None if ip.is_global else "not_global"


def classify_ip(ip: IPAddress, extra_denied: Iterable[IPNetwork] = ()) -> str | None:
    """Причина отказа или None. Вложенный IPv4 (mapped/NAT64/6to4/Teredo) проверяется тоже."""
    candidates: list[IPAddress] = [ip]
    inner = _embedded_ipv4(ip)
    if inner is not None:
        candidates.append(inner)
    for candidate in candidates:
        reason = _reason(candidate)
        if reason is not None:
            return reason if candidate is ip else f"embedded_{reason}"
        for network in extra_denied:
            if candidate.version == network.version and candidate in network:
                return "internal_network"
    return None


def parse_fetch_url(url: str, *, allowed_ports: Iterable[int] = (80, 443)) -> FetchTarget:
    """Строгий разбор: только HTTP(S), без userinfo, без неоднозначных числовых хостов."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL_LENGTH or _BAD_URL_CHARS.search(url):
        raise deny("некорректный URL")
    try:
        parts: SplitResult = urlsplit(url)
        scheme = parts.scheme.lower()
        port = parts.port
        raw_host = parts.hostname
    except ValueError as exc:
        raise deny("некорректный URL") from exc
    if scheme not in DEFAULT_PORTS:
        raise deny("схема")
    if "@" in parts.netloc:
        raise deny("userinfo")
    if not raw_host:
        raise deny("нет хоста")
    host = raw_host.lower().rstrip(".")
    effective_port = port if port is not None else DEFAULT_PORTS[scheme]
    if effective_port not in set(allowed_ports):
        raise deny("порт")

    literal = False
    try:
        ipaddress.ip_address(host)
        literal = True
    except ValueError:
        if _AMBIGUOUS_HOST.fullmatch(host) or host.rsplit(".", 1)[-1].isdigit():
            raise deny("неоднозначный числовой хост") from None
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise deny("имя хоста") from exc
    path_query = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    return FetchTarget(scheme, host, effective_port, path_query, literal)


def validate_resolution(
    addresses: Iterable[str], *, extra_denied: Iterable[IPNetwork] = ()
) -> list[IPAddress]:
    """Весь набор A/AAAA: пусто, нечитаемо или есть запрещённый адрес — отказ всему набору."""
    parsed: list[IPAddress] = []
    for raw in addresses:
        try:
            parsed.append(ipaddress.ip_address(raw))
        except ValueError as exc:
            raise deny("DNS вернул не адрес") from exc
    if not parsed:
        raise deny("DNS без адресов")
    denied = tuple(extra_denied)
    for ip in parsed:
        reason = classify_ip(ip, denied)
        if reason is not None:
            raise deny(reason)
    return parsed


def strip_cross_origin_credentials(
    headers: Mapping[str, str], from_origin: tuple[str, str, int], to_origin: tuple[str, str, int]
) -> dict[str, str]:
    """Authorization/cookies не переносятся между origin."""
    if from_origin == to_origin:
        return dict(headers)
    return {k: v for k, v in headers.items() if k.lower() not in SENSITIVE_HEADERS}


_TOKENISH = re.compile(r"[A-Za-z0-9_\-]{24,}")


def safe_audit_url(url: str) -> str:
    """URL для аудита: без userinfo, значений query и фрагмента, токеноподобные сегменты скрыты."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "…invalid-url…"
    path = "/".join(_TOKENISH.sub("…", seg) for seg in parts.path.split("/"))
    query = "?…" if parts.query else ""
    host = f"[{host}]" if ":" in host else host
    text, _ = redact_text(f"{parts.scheme}://{host}{port}{path}{query}")
    return text


BRIDGE_URLS_ENV = "SWARMDECK_BRIDGE_URLS"
BRIDGE_PORTS = range(12001, 12100)
SEARCH_URL_ENV = "SWARMDECK_SEARCH_URL"


def _bridge_entry(value: str) -> str | None:
    """Мост — только loopback `127.0.0.1:12001–12099` по http (docs/АРХИТЕКТУРА §3.9, B38); иное в список не попадает."""
    try:
        parts = urlsplit(value.strip())
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "http" or parts.hostname != "127.0.0.1" or port not in BRIDGE_PORTS:
        return None
    if parts.username or parts.password or parts.query or parts.fragment:
        return None
    return f"http://127.0.0.1:{port}{parts.path.rstrip('/')}"


def allowed_bridge_url(url: str, env: Mapping[str, str] | None = None) -> bool:
    """Точное совпадение с адресом из `SWARMDECK_BRIDGE_URLS` (список через запятую, задаёт владелец на сервере)."""
    entry = _bridge_entry(url) if isinstance(url, str) else None
    if entry is None:
        return False
    raw = (os.environ if env is None else env).get(BRIDGE_URLS_ENV, "")
    return entry in {e for e in map(_bridge_entry, raw.split(",")) if e}


def _search_entry(url: str) -> str | None:
    if not url or len(url) > MAX_URL_LENGTH:
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if (
        parts.scheme != "http"
        or parts.hostname != "127.0.0.1"
        or port is None
        or port == 0
        or parts.netloc != f"127.0.0.1:{port}"
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or "?" in url
        or "#" in url
    ):
        return None
    return f"http://127.0.0.1:{port}"


def allowed_search_url(url: str, env: Mapping[str, str] | None = None) -> bool:
    """Разрешает только точный loopback endpoint, указанный в `SWARMDECK_SEARCH_URL`."""
    entry = _search_entry(url) if isinstance(url, str) else None
    if entry is None:
        return False
    raw = (os.environ if env is None else env).get(SEARCH_URL_ENV, "")
    configured = _search_entry(raw)
    return configured == entry and url.rstrip("/") == raw.rstrip("/")


_REGISTRY_BAD_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home", ".corp", ".intranet")


def registry_host(base_url: str) -> str:
    """Хост инструмента из реестра: только https, порт 443, DNS-имя (не IP), без userinfo/query/fragment. Отказ — `GuardViolation` B38."""
    if not isinstance(base_url, str) or not base_url or len(base_url) > MAX_URL_LENGTH or _BAD_URL_CHARS.search(base_url):
        raise deny("некорректный адрес инструмента")
    try:
        parts = urlsplit(base_url)
        port = parts.port
        host = parts.hostname
    except ValueError as exc:
        raise deny("некорректный адрес инструмента") from exc
    if parts.scheme.lower() != "https":
        raise deny("инструмент только по https")
    if port not in (None, 443):
        raise deny("порт")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc or parts.query or parts.fragment or "?" in base_url or "#" in base_url:
        raise deny("userinfo/query")
    if not host:
        raise deny("нет хоста")
    host = host.lower().rstrip(".")
    if (
        "." not in host
        or host == "localhost"
        or host.endswith(_REGISTRY_BAD_SUFFIXES)
        or _AMBIGUOUS_HOST.fullmatch(host)
        or ":" in host
        or not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", host)
    ):
        raise deny("хост не публичное имя")
    return host


def allowed_registry_url(url: str, hosts: Iterable[str]) -> bool:
    """Адрес вызова допустим, только если его хост (https:443) совпадает с одним из хостов включённых инструментов реестра."""
    try:
        return registry_host(url) in {h.lower() for h in hosts}
    except GuardViolation:
        return False
