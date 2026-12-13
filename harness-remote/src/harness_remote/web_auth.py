"""Standalone web authentication, host/origin fencing, and pairing primitives (`S138-06`).

This module provides pure-stdlib security primitives for local and opt-in remote
web gateways:

1. Bind-host validation (``validate_web_bind_host``) that always rejects wildcard
   addresses (``0.0.0.0``, ``::``, ``::0``, ``[ :: ]``, ``*``, empty strings)
   and requires explicit ``allow_non_loopback=True`` for non-loopback binds.
2. One-time URL bootstrap tokens (``BootstrapTokenStore``) exchanged atomically
   using ``hmac.compare_digest`` for HMAC-SHA256 signed ``HttpOnly`` session
   cookies (``sign_session_cookie``, ``verify_session_cookie``,
   ``format_set_cookie``) with ``SameSite=Lax``, ``Path=/``,
   ``Cache-Control: no-store``, and automatic ``Secure`` on direct HTTPS or
   ``X-Forwarded-Proto: https`` from a configured trusted proxy.
3. Short one-time pairing codes (``PairingStore``) for linking a second browser
   with bounded pending codes, brute-force attempt limits / temporary lockout
   (``rate_limited``), and optional ``0600`` atomic JSON persistence.
4. Host/Origin fencing (``validate_host_header``, ``validate_origin_header``)
   and the unified ``WebAuthGate`` facade for gateway integration.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

DEFAULT_COOKIE_NAME = "sqwidix_web_session"
DEFAULT_BOOTSTRAP_TTL_SECONDS = 300.0
DEFAULT_SESSION_TTL_SECONDS = 86400.0
DEFAULT_PAIRING_TTL_SECONDS = 180.0
DEFAULT_MAX_PENDING_PAIRINGS = 3
DEFAULT_PAIRING_MAX_ATTEMPTS = 5
DEFAULT_PAIRING_LOCKOUT_SECONDS = 60.0
DEFAULT_MAX_PENDING_BOOTSTRAP = 64

SAFE_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
UNSAFE_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# Ambiguity-free uppercase Crockford-style alphabet (excludes 0/O, 1/I/L).
_PAIRING_ALPHABET = "ABCDEFGHJKMNPQRSTVWXYZ23456789"
_HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_PORT_RE = re.compile(r"^(?:0|[1-9][0-9]{0,4})$")


class WebAuthError(Exception):
    """Base error for web authentication, pairing, and host/origin fencing."""

    code: str = "web_auth_error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class WebAuthConfigError(WebAuthError, ValueError):
    """Invalid bind host, proxy configuration, or auth parameter."""

    code = "invalid_config"


class WebAuthTokenError(WebAuthError):
    """Invalid, expired, tampered, or already-consumed token or cookie."""

    code = "invalid_token"


class WebAuthPairingError(WebAuthError):
    """Invalid, expired, or unavailable pairing code."""

    code = "invalid_pairing_code"


class PairingLimitError(WebAuthPairingError):
    """Too many active pending pairing codes."""

    code = "pairing_limit_exceeded"


class PairingRateLimitedError(WebAuthPairingError):
    """Pairing code redemption temporarily locked out after failed attempts."""

    code = "rate_limited"

    def __init__(self, message: str, *, retry_after: float) -> None:
        super().__init__(message, code="rate_limited")
        self.retry_after = max(0.0, float(retry_after))


class WebAuthFenceError(WebAuthError, ValueError):
    """Host or Origin header failed security fence validation."""

    code = "fence_rejected"


class WebAuthHostError(WebAuthFenceError):
    """Missing, malformed, or disallowed HTTP Host header."""

    code = "invalid_host"


class WebAuthOriginError(WebAuthFenceError):
    """Missing, null, malformed, or disallowed HTTP Origin header."""

    code = "invalid_origin"


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64u_decode(text: str) -> bytes:
    if not text or not isinstance(text, str):
        raise WebAuthTokenError("malformed encoded payload")
    if any(ch.isspace() for ch in text):
        raise WebAuthTokenError("malformed encoded payload")
    pad = "=" * (-len(text) % 4)
    try:
        return base64.urlsafe_b64decode((text + pad).encode("ascii"))
    except (binascii.Error, UnicodeEncodeError, ValueError) as exc:
        raise WebAuthTokenError("malformed encoded payload") from exc


def _coerce_key_bytes(signing_key: bytes | str) -> bytes:
    if isinstance(signing_key, bytes):
        raw = signing_key
    elif isinstance(signing_key, str):
        raw = signing_key.encode("utf-8")
    else:
        raise WebAuthConfigError("signing key must be bytes or str")
    if not raw:
        raise WebAuthConfigError("signing key must not be empty")
    return raw


def _has_control_or_space(value: str) -> bool:
    return any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _strip_ipv6_brackets(host: str) -> tuple[str, bool]:
    if host.startswith("[") or host.endswith("]"):
        if not (host.startswith("[") and host.endswith("]")):
            raise WebAuthConfigError("unbalanced IPv6 brackets in host")
        inner = host[1:-1]
        if not inner:
            raise WebAuthConfigError("empty IPv6 bracketed host")
        return inner, True
    return host, False


def _is_unspecified_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip.is_unspecified:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped.is_unspecified
    return False


def _is_loopback_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip.is_loopback:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped.is_loopback
    return False


def _is_valid_hostname(host: str) -> bool:
    if not host or len(host) > 253:
        return False
    if host.endswith(".") or host.startswith(".") or ".." in host:
        return False
    labels = host.split(".")
    if labels[-1].isdigit():
        return False
    return all(_HOSTNAME_LABEL_RE.match(label) is not None for label in labels)


def _canonicalize_host_token(raw_host: str, *, allow_brackets: bool = True) -> tuple[str, bool]:
    """Validate syntax and return ``(canonical_host, is_loopback)``.

    Rejects wildcard/unspecified addresses, empty strings, schemes, ports,
    userinfo, paths, whitespace, and control characters.
    """
    if not isinstance(raw_host, str):
        raise WebAuthConfigError("bind host must be a string")
    if not raw_host or _has_control_or_space(raw_host):
        raise WebAuthConfigError("bind host must be a non-empty host without whitespace")
    if "*" in raw_host:
        raise WebAuthConfigError("wildcard bind host is forbidden")
    if any(sep in raw_host for sep in ("/", "\\", "?", "#", "@", ",")):
        raise WebAuthConfigError("bind host contains forbidden URL/path characters")

    unwrapped, had_brackets = _strip_ipv6_brackets(raw_host)
    if had_brackets and not allow_brackets:
        raise WebAuthConfigError("unexpected brackets in host")

    # Try IP address first (handles IPv4 and IPv6 including zone IDs).
    try:
        ip = ipaddress.ip_address(unwrapped)
    except ValueError:
        ip = None

    if ip is not None:
        if had_brackets and not isinstance(ip, ipaddress.IPv6Address):
            raise WebAuthConfigError("only IPv6 addresses may use bracket notation")
        if _is_unspecified_ip(ip):
            raise WebAuthConfigError("wildcard/unspecified bind address is forbidden")
        if ip.is_multicast:
            raise WebAuthConfigError("multicast address cannot be used as bind host")
        return str(ip), _is_loopback_ip(ip)

    if had_brackets or ":" in unwrapped:
        # Either malformed IPv6 or host:port / scheme://host.
        raise WebAuthConfigError("invalid IPv6 literal or unexpected port/scheme in bind host")

    lowered = unwrapped.lower()
    if not _is_valid_hostname(lowered):
        raise WebAuthConfigError("invalid hostname in bind host")

    is_loopback = lowered == "localhost"
    return lowered, is_loopback


def validate_web_bind_host(host: str, *, allow_non_loopback: bool = False) -> str:
    """Validate and normalize a web gateway bind host.

    Always refuses wildcard / unspecified bind targets (``0.0.0.0``, ``::``,
    ``::0``, ``[::]``, ``*``, empty string) regardless of ``allow_non_loopback``.
    Loopback hosts (``127.0.0.1``, ``::1``, ``[::1]``, ``localhost``, and
    ``127.0.0.0/8``) are allowed by default; explicit non-loopback hosts or IPs
    are allowed only when ``allow_non_loopback=True``.
    """
    canonical, is_loopback = _canonicalize_host_token(host, allow_brackets=True)
    if not is_loopback and not allow_non_loopback:
        raise WebAuthConfigError(
            "non-loopback web bind host requires explicit allow_non_loopback=True"
        )
    return canonical


def is_loopback_host(host: str) -> bool:
    """Return True if *host* is a valid non-wildcard loopback host or IP."""
    try:
        _, is_loopback = _canonicalize_host_token(host, allow_brackets=True)
    except WebAuthConfigError:
        return False
    return is_loopback


def _get_header_ci(headers: Mapping[str, str] | None, name: str) -> str | None:
    if not headers:
        return None
    target = name.lower()
    found: str | None = None
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == target:
            if found is not None:
                raise WebAuthFenceError(f"duplicate header {target!r}")
            found = value
    return found


def _parse_trusted_proxy_networks(
    trusted_proxies: Iterable[str] | None,
) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    if not trusted_proxies:
        return ()
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for item in trusted_proxies:
        if not isinstance(item, str) or not item.strip():
            raise WebAuthConfigError("trusted proxy entry must be a non-empty IP or CIDR")
        raw = item.strip()
        if raw.startswith("[") and raw.endswith("]"):
            raw = raw[1:-1]
        try:
            nets.append(ipaddress.ip_network(raw, strict=False))
        except ValueError as exc:
            raise WebAuthConfigError(f"invalid trusted proxy network: {item!r}") from exc
    return tuple(nets)


def is_trusted_proxy(remote_addr: str | None, trusted_proxies: Iterable[str] | None) -> bool:
    """Return True if *remote_addr* belongs to one of *trusted_proxies*."""
    if not remote_addr or not trusted_proxies:
        return False
    nets = _parse_trusted_proxy_networks(trusted_proxies)
    if not nets:
        return False
    raw = remote_addr.strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return False

    candidates: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [addr]
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        candidates.append(addr.ipv4_mapped)

    for cand in candidates:
        for net in nets:
            if cand.version == net.version and cand in net:
                return True
    return False


def is_request_https(
    *,
    scheme: str | None = None,
    headers: Mapping[str, str] | None = None,
    remote_addr: str | None = None,
    trusted_proxies: Iterable[str] | None = None,
    is_https: bool = False,
) -> bool:
    """Determine whether a request arrived over HTTPS.

    Trusts ``X-Forwarded-Proto: https`` ONLY when ``remote_addr`` matches an
    entry in ``trusted_proxies``.
    """
    if is_https:
        return True
    if scheme is not None and scheme.strip().lower() in ("https", "wss"):
        return True
    if headers and is_trusted_proxy(remote_addr, trusted_proxies):
        try:
            proto_raw = _get_header_ci(headers, "x-forwarded-proto")
        except WebAuthFenceError:
            return False
        if proto_raw:
            first_proto = proto_raw.split(",")[0].strip().lower()
            if first_proto in ("https", "wss"):
                return True
    return False


@dataclass(frozen=True)
class SessionClaims:
    """Verified claims extracted from a signed HMAC-SHA256 session cookie."""

    session_id: str
    issued_at: float
    expires_at: float
    subject: str = "web"
    claims: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SessionIssueResult:
    """Result of exchanging a bootstrap token or pairing code for a session cookie."""

    session_id: str
    cookie_name: str
    cookie_value: str
    set_cookie: str
    headers: Mapping[str, str]
    secure: bool
    expires_at: float
    subject: str

    def __repr__(self) -> str:
        return (
            f"SessionIssueResult(session_id={self.session_id!r}, "
            f"cookie_name={self.cookie_name!r}, secure={self.secure!r}, "
            f"expires_at={self.expires_at!r}, subject={self.subject!r})"
        )


def sign_session_cookie(
    signing_key: bytes | str,
    *,
    session_id: str | None = None,
    ttl_seconds: float = DEFAULT_SESSION_TTL_SECONDS,
    now: float | None = None,
    subject: str = "web",
    claims: Mapping[str, Any] | None = None,
) -> str:
    """Sign a stateless HMAC-SHA256 session cookie value."""
    key = _coerce_key_bytes(signing_key)
    if ttl_seconds <= 0:
        raise WebAuthConfigError("session ttl_seconds must be positive")
    issued_at = float(time.time() if now is None else now)
    expires_at = issued_at + float(ttl_seconds)
    sid = session_id if session_id is not None else secrets.token_urlsafe(18)
    if not isinstance(sid, str) or not sid or _has_control_or_space(sid):
        raise WebAuthConfigError("session_id must be a non-empty string without whitespace")
    if not isinstance(subject, str) or not subject:
        raise WebAuthConfigError("subject must be a non-empty string")

    payload: dict[str, Any] = {
        "v": 1,
        "sid": sid,
        "sub": subject,
        "iat": issued_at,
        "exp": expires_at,
    }
    if claims:
        for k, v in claims.items():
            if k in payload:
                raise WebAuthConfigError(f"reserved session claim key: {k!r}")
            payload[k] = v

    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = _b64u_encode(encoded)
    sig = hmac.new(key, payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64u_encode(sig)}"


def verify_session_cookie(
    cookie_value: str,
    signing_key: bytes | str,
    *,
    now: float | None = None,
) -> SessionClaims:
    """Verify an HMAC-SHA256 signed session cookie using ``hmac.compare_digest``."""
    key = _coerce_key_bytes(signing_key)
    if not isinstance(cookie_value, str) or not cookie_value or _has_control_or_space(cookie_value):
        raise WebAuthTokenError("invalid session cookie")
    parts = cookie_value.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise WebAuthTokenError("invalid session cookie")

    payload_b64, sig_b64 = parts
    expected_sig = hmac.new(key, payload_b64.encode("ascii"), hashlib.sha256).digest()
    provided_sig = _b64u_decode(sig_b64)
    if not hmac.compare_digest(expected_sig, provided_sig):
        raise WebAuthTokenError("invalid session cookie signature")

    try:
        raw_json = _b64u_decode(payload_b64).decode("utf-8")
        payload = json.loads(raw_json)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WebAuthTokenError("invalid session cookie payload") from exc

    if not isinstance(payload, dict) or payload.get("v") != 1:
        raise WebAuthTokenError("unsupported session cookie version")

    sid = payload.get("sid")
    sub = payload.get("sub", "web")
    iat = payload.get("iat")
    exp = payload.get("exp")
    if (
        not isinstance(sid, str)
        or not sid
        or not isinstance(sub, str)
        or not isinstance(iat, (int, float))
        or isinstance(iat, bool)
        or not isinstance(exp, (int, float))
        or isinstance(exp, bool)
    ):
        raise WebAuthTokenError("malformed session cookie claims")

    current = float(time.time() if now is None else now)
    if current >= float(exp):
        raise WebAuthTokenError("session cookie expired")

    extra = {k: v for k, v in payload.items() if k not in {"v", "sid", "sub", "iat", "exp"}}
    return SessionClaims(
        session_id=sid,
        issued_at=float(iat),
        expires_at=float(exp),
        subject=sub,
        claims=extra,
    )


def extract_cookie_from_header(
    cookie_header: str | None,
    cookie_name: str = DEFAULT_COOKIE_NAME,
) -> str | None:
    """Extract *cookie_name* from an HTTP ``Cookie`` header string."""
    if not cookie_header or not isinstance(cookie_header, str):
        return None
    for segment in cookie_header.split(";"):
        part = segment.strip()
        if not part or "=" not in part:
            continue
        name, _, value = part.partition("=")
        if name.strip() == cookie_name:
            val = value.strip()
            if len(val) >= 2 and val.startswith('"') and val.endswith('"'):
                val = val[1:-1]
            return val or None
    return None


def format_set_cookie(
    cookie_value: str,
    *,
    cookie_name: str = DEFAULT_COOKIE_NAME,
    max_age: int | None = None,
    path: str = "/",
    same_site: str = "Lax",
    http_only: bool = True,
    secure: bool | None = None,
    scheme: str | None = None,
    headers: Mapping[str, str] | None = None,
    remote_addr: str | None = None,
    trusted_proxies: Iterable[str] | None = None,
    is_https: bool = False,
) -> str:
    """Format a hardened ``Set-Cookie`` header value.

    Defaults to ``Path=/``, ``HttpOnly``, ``SameSite=Lax``, and adds ``Secure``
    automatically when ``secure=True``, ``is_https=True``, ``scheme`` is HTTPS,
    or ``X-Forwarded-Proto: https`` comes from a trusted proxy.
    """
    if not isinstance(cookie_name, str) or not cookie_name or _has_control_or_space(cookie_name):
        raise WebAuthConfigError("invalid cookie name")
    if any(ch in cookie_name for ch in ("=", ";", ",")):
        raise WebAuthConfigError("invalid cookie name")
    if not isinstance(cookie_value, str) or _has_control_or_space(cookie_value) or ";" in cookie_value:
        raise WebAuthConfigError("invalid cookie value")
    if not isinstance(path, str) or not path.startswith("/") or _has_control_or_space(path) or ";" in path:
        raise WebAuthConfigError("invalid cookie path")
    if same_site not in ("Lax", "Strict", "None"):
        raise WebAuthConfigError("same_site must be Lax, Strict, or None")

    if secure is None:
        effective_secure = is_request_https(
            scheme=scheme,
            headers=headers,
            remote_addr=remote_addr,
            trusted_proxies=trusted_proxies,
            is_https=is_https,
        )
    else:
        effective_secure = bool(secure)

    parts = [f"{cookie_name}={cookie_value}", f"Path={path}"]
    if max_age is not None:
        if isinstance(max_age, bool) or not isinstance(max_age, int) or max_age < 0:
            raise WebAuthConfigError("max_age must be a non-negative integer")
        parts.append(f"Max-Age={max_age}")
    if http_only:
        parts.append("HttpOnly")
    if effective_secure:
        parts.append("Secure")
    parts.append(f"SameSite={same_site}")
    return "; ".join(parts)


def format_auth_headers(set_cookie_value: str) -> dict[str, str]:
    """Return response headers pairing ``Set-Cookie`` with ``Cache-Control: no-store``."""
    return {
        "Set-Cookie": set_cookie_value,
        "Cache-Control": "no-store",
    }


@dataclass(frozen=True)
class _BootstrapEntry:
    entry_id: str
    digest: bytes
    created_at: float
    expires_at: float


class BootstrapTokenStore:
    """Thread-safe one-time bootstrap URL token store with atomic burn."""

    def __init__(
        self,
        *,
        signing_key: bytes | str | None = None,
        default_ttl_seconds: float = DEFAULT_BOOTSTRAP_TTL_SECONDS,
        max_pending: int = DEFAULT_MAX_PENDING_BOOTSTRAP,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if default_ttl_seconds <= 0:
            raise WebAuthConfigError("default_ttl_seconds must be positive")
        if max_pending < 1:
            raise WebAuthConfigError("max_pending must be at least 1")
        self._key = (
            _coerce_key_bytes(signing_key)
            if signing_key is not None
            else secrets.token_bytes(32)
        )
        self._default_ttl = float(default_ttl_seconds)
        self._max_pending = int(max_pending)
        self._clock = clock or time.time
        self._lock = threading.Lock()
        self._entries: dict[str, _BootstrapEntry] = {}

    def _token_digest(self, token: str) -> bytes:
        return hmac.new(self._key, token.encode("utf-8"), hashlib.sha256).digest()

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, entry in self._entries.items() if now >= entry.expires_at]
        for k in expired:
            del self._entries[k]

    def issue_bootstrap_token(self, ttl_seconds: float | None = None) -> str:
        """Issue a new single-use bootstrap token with bounded TTL."""
        ttl = self._default_ttl if ttl_seconds is None else float(ttl_seconds)
        if ttl <= 0:
            raise WebAuthConfigError("bootstrap ttl_seconds must be positive")
        token = secrets.token_urlsafe(32)
        digest = self._token_digest(token)
        now = float(self._clock())
        with self._lock:
            self._prune_locked(now)
            if len(self._entries) >= self._max_pending:
                # Evict oldest entry to keep store bounded without DoS on owner issuance.
                oldest_key = min(self._entries, key=lambda k: self._entries[k].created_at)
                del self._entries[oldest_key]
            entry_id = secrets.token_hex(8)
            self._entries[entry_id] = _BootstrapEntry(
                entry_id=entry_id,
                digest=digest,
                created_at=now,
                expires_at=now + ttl,
            )
        return token

    def consume_bootstrap_token(self, token: str) -> None:
        """Atomically verify and burn a bootstrap token using ``hmac.compare_digest``.

        Raises ``WebAuthTokenError`` on missing, unknown, expired, or reused tokens.
        """
        if (
            not isinstance(token, str)
            or not token
            or len(token) > 4096
            or _has_control_or_space(token)
        ):
            raise WebAuthTokenError("invalid or expired bootstrap token")

        candidate_digest = self._token_digest(token)
        now = float(self._clock())

        with self._lock:
            matched_key: str | None = None
            matched_entry: _BootstrapEntry | None = None
            for key, entry in list(self._entries.items()):
                if hmac.compare_digest(entry.digest, candidate_digest):
                    matched_key = key
                    matched_entry = entry
            # Always prune expired entries after constant-scan comparison.
            if matched_key is not None:
                del self._entries[matched_key]
            self._prune_locked(now)

        if matched_entry is None or now >= matched_entry.expires_at:
            raise WebAuthTokenError("invalid or expired bootstrap token")

    def exchange_bootstrap_token(
        self,
        token: str,
        *,
        cookie_name: str = DEFAULT_COOKIE_NAME,
        session_ttl_seconds: float = DEFAULT_SESSION_TTL_SECONDS,
        subject: str = "owner_bootstrap",
        headers: Mapping[str, str] | None = None,
        scheme: str | None = None,
        remote_addr: str | None = None,
        trusted_proxies: Iterable[str] | None = None,
        is_https: bool = False,
    ) -> SessionIssueResult:
        """Atomically burn *token* and mint a signed ``HttpOnly`` session cookie."""
        self.consume_bootstrap_token(token)
        now = float(self._clock())
        sid = secrets.token_urlsafe(18)
        ttl = float(session_ttl_seconds)
        cookie_val = sign_session_cookie(
            self._key,
            session_id=sid,
            ttl_seconds=ttl,
            now=now,
            subject=subject,
        )
        secure = is_request_https(
            scheme=scheme,
            headers=headers,
            remote_addr=remote_addr,
            trusted_proxies=trusted_proxies,
            is_https=is_https,
        )
        set_cookie = format_set_cookie(
            cookie_val,
            cookie_name=cookie_name,
            max_age=int(ttl),
            path="/",
            same_site="Lax",
            http_only=True,
            secure=secure,
        )
        return SessionIssueResult(
            session_id=sid,
            cookie_name=cookie_name,
            cookie_value=cookie_val,
            set_cookie=set_cookie,
            headers=format_auth_headers(set_cookie),
            secure=secure,
            expires_at=now + ttl,
            subject=subject,
        )

    def pending_count(self) -> int:
        now = float(self._clock())
        with self._lock:
            self._prune_locked(now)
            return len(self._entries)

    def diagnostics(self) -> dict[str, Any]:
        return {"pending_bootstrap_tokens": self.pending_count()}

    def __repr__(self) -> str:
        return f"BootstrapTokenStore(pending={self.pending_count()})"


@dataclass(frozen=True)
class PairingCodeInfo:
    """Issued one-time pairing code for linking a second browser."""

    code_id: str
    code: str
    created_at: float
    expires_at: float
    ttl_seconds: float
    label: str | None = None

    def __repr__(self) -> str:
        return (
            f"PairingCodeInfo(code_id={self.code_id!r}, "
            f"expires_at={self.expires_at!r}, ttl_seconds={self.ttl_seconds!r}, "
            f"label={self.label!r})"
        )


@dataclass(frozen=True)
class PairingRedemption:
    """Result of successfully redeeming a one-time pairing code."""

    code_id: str
    label: str | None
    redeemed_at: float


@dataclass
class _PairingRecord:
    code_id: str
    salt_hex: str
    digest_hex: str
    created_at: float
    expires_at: float
    label: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "code_id": self.code_id,
            "salt_hex": self.salt_hex,
            "digest_hex": self.digest_hex,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "label": self.label,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> _PairingRecord:
        return cls(
            code_id=str(data["code_id"]),
            salt_hex=str(data["salt_hex"]),
            digest_hex=str(data["digest_hex"]),
            created_at=float(data["created_at"]),
            expires_at=float(data["expires_at"]),
            label=None if data.get("label") is None else str(data["label"]),
        )


@dataclass
class _ClientAttemptState:
    failed_attempts: int = 0
    lockout_until: float = 0.0

    def to_json(self) -> dict[str, Any]:
        return {
            "failed_attempts": self.failed_attempts,
            "lockout_until": self.lockout_until,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> _ClientAttemptState:
        return cls(
            failed_attempts=int(data.get("failed_attempts", 0)),
            lockout_until=float(data.get("lockout_until", 0.0)),
        )


def _atomic_write_json_0600(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write JSON state to *path* with strict ``0600`` permissions."""
    parent = path.parent
    os.makedirs(parent, mode=0o700, exist_ok=True)
    serialized = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            os.chmod(tmp_path, 0o600)
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _normalize_pairing_code(code: str) -> str:
    if not isinstance(code, str):
        raise WebAuthPairingError("invalid or expired pairing code")
    cleaned = "".join(ch for ch in code.strip() if ch not in ("-", " ")).upper()
    if not cleaned or len(cleaned) > 64 or not cleaned.isalnum():
        raise WebAuthPairingError("invalid or expired pairing code")
    return cleaned


def _hash_pairing_code(normalized_code: str, salt: bytes) -> bytes:
    return hmac.new(salt, normalized_code.encode("ascii"), hashlib.sha256).digest()


class PairingStore:
    """One-time short pairing code store for onboarding a second browser.

    Features:
    - Bounded active pending codes (``max_pending``).
    - Per-client brute-force protection (``max_attempts`` + temporary lockout
      raising ``PairingRateLimitedError`` with ``code='rate_limited'``).
    - Optional atomic disk persistence strictly with mode ``0600`` (storing
      only salted HMAC-SHA256 digests, never plaintext pairing codes).
    """

    def __init__(
        self,
        *,
        storage_path: Path | str | None = None,
        default_ttl_seconds: float = DEFAULT_PAIRING_TTL_SECONDS,
        max_pending: int = DEFAULT_MAX_PENDING_PAIRINGS,
        max_attempts: int = DEFAULT_PAIRING_MAX_ATTEMPTS,
        lockout_seconds: float = DEFAULT_PAIRING_LOCKOUT_SECONDS,
        code_length: int = 8,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if default_ttl_seconds <= 0:
            raise WebAuthConfigError("default_ttl_seconds must be positive")
        if max_pending < 1:
            raise WebAuthConfigError("max_pending must be at least 1")
        if max_attempts < 1:
            raise WebAuthConfigError("max_attempts must be at least 1")
        if lockout_seconds <= 0:
            raise WebAuthConfigError("lockout_seconds must be positive")
        if code_length < 6 or code_length > 32:
            raise WebAuthConfigError("code_length must be between 6 and 32")

        self._storage_path = Path(storage_path) if storage_path is not None else None
        self._default_ttl = float(default_ttl_seconds)
        self._max_pending = int(max_pending)
        self._max_attempts = int(max_attempts)
        self._lockout_seconds = float(lockout_seconds)
        self._code_length = int(code_length)
        self._clock = clock or time.time
        self._lock = threading.Lock()
        self._records: dict[str, _PairingRecord] = {}
        self._attempts: dict[str, _ClientAttemptState] = {}

        if self._storage_path is not None:
            self._load_locked()

    def _load_locked(self) -> None:
        assert self._storage_path is not None
        if not self._storage_path.exists():
            return
        try:
            raw = self._storage_path.read_bytes().decode("utf-8")
            data = json.loads(raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WebAuthConfigError("failed to read pairing store state") from exc

        if not isinstance(data, dict) or data.get("version") != 1:
            raise WebAuthConfigError("invalid pairing store state format")

        records: dict[str, _PairingRecord] = {}
        for item in data.get("records", []):
            try:
                rec = _PairingRecord.from_json(item)
            except (KeyError, TypeError, ValueError) as exc:
                raise WebAuthConfigError("invalid pairing record in state file") from exc
            records[rec.code_id] = rec

        attempts: dict[str, _ClientAttemptState] = {}
        raw_attempts = data.get("attempts", {})
        if isinstance(raw_attempts, dict):
            for client_key, state in raw_attempts.items():
                if isinstance(client_key, str) and isinstance(state, dict):
                    attempts[client_key] = _ClientAttemptState.from_json(state)

        self._records = records
        self._attempts = attempts
        self._prune_locked(float(self._clock()))

    def _save_locked(self) -> None:
        if self._storage_path is None:
            return
        payload = {
            "version": 1,
            "records": [rec.to_json() for rec in self._records.values()],
            "attempts": {k: v.to_json() for k, v in self._attempts.items()},
        }
        _atomic_write_json_0600(self._storage_path, payload)

    def _prune_locked(self, now: float) -> bool:
        expired = [cid for cid, rec in self._records.items() if now >= rec.expires_at]
        for cid in expired:
            del self._records[cid]
        cleared_clients = [
            key
            for key, st in self._attempts.items()
            if st.lockout_until > 0.0 and now >= st.lockout_until
        ]
        for key in cleared_clients:
            del self._attempts[key]
        return bool(expired or cleared_clients)

    def _generate_human_code(self) -> tuple[str, str]:
        chars = [secrets.choice(_PAIRING_ALPHABET) for _ in range(self._code_length)]
        normalized = "".join(chars)
        if self._code_length >= 8 and self._code_length % 2 == 0:
            half = self._code_length // 2
            display = f"{normalized[:half]}-{normalized[half:]}"
        else:
            display = normalized
        return display, normalized

    def create_pairing_code(
        self,
        *,
        ttl_seconds: float | None = None,
        label: str | None = None,
    ) -> PairingCodeInfo:
        """Create a short single-use pairing code for linking a second browser."""
        ttl = self._default_ttl if ttl_seconds is None else float(ttl_seconds)
        if ttl <= 0:
            raise WebAuthConfigError("pairing ttl_seconds must be positive")
        if label is not None and (not isinstance(label, str) or len(label) > 128):
            raise WebAuthConfigError("pairing label must be a string up to 128 characters")

        display_code, normalized = self._generate_human_code()
        salt = secrets.token_bytes(16)
        digest = _hash_pairing_code(normalized, salt)
        code_id = secrets.token_hex(8)

        now = float(self._clock())
        with self._lock:
            self._prune_locked(now)
            if len(self._records) >= self._max_pending:
                self._save_locked()
                raise PairingLimitError("maximum active pending pairing codes reached")
            self._records[code_id] = _PairingRecord(
                code_id=code_id,
                salt_hex=salt.hex(),
                digest_hex=digest.hex(),
                created_at=now,
                expires_at=now + ttl,
                label=label,
            )
            self._save_locked()

        return PairingCodeInfo(
            code_id=code_id,
            code=display_code,
            created_at=now,
            expires_at=now + ttl,
            ttl_seconds=ttl,
            label=label,
        )

    def redeem_pairing_code(
        self,
        code: str,
        *,
        client_id: str | None = None,
    ) -> PairingRedemption:
        """Verify and atomically burn a pairing code, enforcing lockout limits."""
        client_key = client_id.strip() if isinstance(client_id, str) and client_id.strip() else "default"
        now = float(self._clock())

        with self._lock:
            changed = self._prune_locked(now)
            state = self._attempts.setdefault(client_key, _ClientAttemptState())
            if state.lockout_until > now:
                if changed:
                    self._save_locked()
                raise PairingRateLimitedError(
                    "pairing attempts rate_limited; retry later",
                    retry_after=state.lockout_until - now,
                )

            try:
                normalized = _normalize_pairing_code(code)
            except WebAuthPairingError:
                self._record_failure_locked(state, now)
                raise

            matched_record: _PairingRecord | None = None
            for rec in list(self._records.values()):
                salt = bytes.fromhex(rec.salt_hex)
                expected = bytes.fromhex(rec.digest_hex)
                candidate = _hash_pairing_code(normalized, salt)
                if hmac.compare_digest(expected, candidate):
                    matched_record = rec

            if matched_record is not None:
                del self._records[matched_record.code_id]
                if now < matched_record.expires_at:
                    self._attempts.pop(client_key, None)
                    self._save_locked()
                    return PairingRedemption(
                        code_id=matched_record.code_id,
                        label=matched_record.label,
                        redeemed_at=now,
                    )

            self._record_failure_locked(state, now)
            raise WebAuthPairingError("invalid or expired pairing code")

    def _record_failure_locked(self, state: _ClientAttemptState, now: float) -> None:
        state.failed_attempts += 1
        if state.failed_attempts >= self._max_attempts:
            state.lockout_until = now + self._lockout_seconds
            state.failed_attempts = 0
            self._save_locked()
            raise PairingRateLimitedError(
                "too many failed pairing attempts; rate_limited",
                retry_after=self._lockout_seconds,
            )
        self._save_locked()

    def pending_count(self) -> int:
        now = float(self._clock())
        with self._lock:
            if self._prune_locked(now):
                self._save_locked()
            return len(self._records)

    def diagnostics(self) -> dict[str, Any]:
        now = float(self._clock())
        with self._lock:
            if self._prune_locked(now):
                self._save_locked()
            locked_clients = sum(1 for st in self._attempts.values() if st.lockout_until > now)
            return {
                "pending_pairing_codes": len(self._records),
                "max_pending_pairings": self._max_pending,
                "locked_out_clients": locked_clients,
                "persisted": self._storage_path is not None,
            }

    def __repr__(self) -> str:
        diag = self.diagnostics()
        return (
            f"PairingStore(pending={diag['pending_pairing_codes']}, "
            f"max_pending={diag['max_pending_pairings']}, "
            f"locked_out_clients={diag['locked_out_clients']})"
        )


def _parse_port_str(port_str: str) -> int:
    if not _PORT_RE.match(port_str):
        raise WebAuthHostError("invalid port in Host header")
    port = int(port_str)
    if port < 1 or port > 65535:
        raise WebAuthHostError("port out of valid range in Host header")
    return port


def _parse_host_and_port(raw: str) -> tuple[str, int | None, bool]:
    """Parse a Host header value into ``(canonical_host, port, is_ipv6)``."""
    if not isinstance(raw, str) or not raw or _has_control_or_space(raw):
        raise WebAuthHostError("missing or malformed Host header")
    if any(ch in raw for ch in ("/", "\\", "?", "#", "@", ",", "*")):
        raise WebAuthHostError("Host header contains forbidden characters")

    if raw.startswith("["):
        end_bracket = raw.find("]")
        if end_bracket <= 1:
            raise WebAuthHostError("malformed IPv6 Host header")
        ipv6_part = raw[1:end_bracket]
        rest = raw[end_bracket + 1 :]
        try:
            ip = ipaddress.ip_address(ipv6_part)
        except ValueError as exc:
            raise WebAuthHostError("invalid IPv6 literal in Host header") from exc
        if not isinstance(ip, ipaddress.IPv6Address) or _is_unspecified_ip(ip):
            raise WebAuthHostError("invalid IPv6 Host header")
        port: int | None = None
        if rest:
            if not rest.startswith(":"):
                raise WebAuthHostError("unexpected trailing characters in IPv6 Host header")
            port = _parse_port_str(rest[1:])
        return str(ip), port, True

    if "]" in raw:
        raise WebAuthHostError("unmatched bracket in Host header")

    if ":" in raw:
        host_part, sep, port_part = raw.partition(":")
        if ":" in port_part or not host_part or not port_part:
            raise WebAuthHostError("malformed host:port in Host header")
        port = _parse_port_str(port_part)
    else:
        host_part = raw
        port = None

    try:
        ip = ipaddress.ip_address(host_part)
    except ValueError:
        ip = None

    if ip is not None:
        if isinstance(ip, ipaddress.IPv6Address):
            raise WebAuthHostError("IPv6 Host header must use bracket notation")
        if _is_unspecified_ip(ip):
            raise WebAuthHostError("unspecified IP not allowed in Host header")
        return str(ip), port, False

    lowered = host_part.lower()
    if not _is_valid_hostname(lowered):
        raise WebAuthHostError("invalid hostname in Host header")
    return lowered, port, False


def _normalize_allowed_host_entries(
    allowed_hosts: Iterable[str],
    default_port: int | None,
) -> set[tuple[str, int | None]]:
    entries: set[tuple[str, int | None]] = set()
    for raw in allowed_hosts:
        if not isinstance(raw, str) or not raw:
            raise WebAuthConfigError("allowed_hosts entries must be non-empty strings")
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError:
            ip = None
        if isinstance(ip, ipaddress.IPv6Address):
            if _is_unspecified_ip(ip):
                raise WebAuthConfigError("unspecified IP not allowed in allowed_hosts")
            entries.add((str(ip), default_port))
            continue
        try:
            host, port, _ = _parse_host_and_port(raw)
        except WebAuthHostError as exc:
            raise WebAuthConfigError(f"invalid allowed_hosts entry: {exc}") from exc
        entries.add((host, port if port is not None else default_port))
    return entries


def validate_host_header(
    host_header: str | None,
    *,
    allowed_hosts: Iterable[str],
    allowed_port: int | None = None,
    scheme: str | None = None,
) -> str:
    """Validate an HTTP ``Host`` header against *allowed_hosts* and *allowed_port*.

    Protects against DNS rebinding and missing/malformed ``Host`` headers.
    Returns the canonicalized ``Host`` string (for example ``127.0.0.1:8080``
    or ``[::1]:8080``).
    """
    if host_header is None:
        raise WebAuthHostError("missing Host header")

    if allowed_port is not None:
        if isinstance(allowed_port, bool) or not isinstance(allowed_port, int) or not (1 <= allowed_port <= 65535):
            raise WebAuthConfigError("allowed_port must be an integer between 1 and 65535")

    req_host, req_port, is_ipv6 = _parse_host_and_port(host_header)
    allowed_entries = _normalize_allowed_host_entries(allowed_hosts, allowed_port)
    if not allowed_entries:
        raise WebAuthConfigError("allowed_hosts must not be empty")

    matched = False
    for exp_host, exp_port in allowed_entries:
        if req_host != exp_host:
            continue
        if exp_port is None:
            matched = True
            break
        if req_port == exp_port:
            matched = True
            break
        if req_port is None:
            norm_scheme = scheme.lower() if scheme else None
            if (exp_port == 80 and norm_scheme in (None, "http")) or (
                exp_port == 443 and norm_scheme in (None, "https")
            ):
                matched = True
                break

    if not matched:
        raise WebAuthHostError("Host header is not in allowed hosts")

    formatted_host = f"[{req_host}]" if is_ipv6 else req_host
    return f"{formatted_host}:{req_port}" if req_port is not None else formatted_host


def _default_port_for_scheme(scheme: str) -> int:
    if scheme == "http":
        return 80
    if scheme == "https":
        return 443
    raise WebAuthOriginError("unsupported origin scheme")


def _parse_origin_tuple(origin_raw: str) -> tuple[str, str, int, bool]:
    if not isinstance(origin_raw, str) or not origin_raw or _has_control_or_space(origin_raw):
        raise WebAuthOriginError("invalid Origin header")
    if origin_raw.lower() == "null":
        raise WebAuthOriginError("null Origin is forbidden")

    parsed = urlsplit(origin_raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise WebAuthOriginError("Origin scheme must be http or https")
    if parsed.username is not None or parsed.password is not None:
        raise WebAuthOriginError("Origin must not include userinfo")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise WebAuthOriginError("Origin must not include path, query, or fragment")
    # Strict origin syntax forbids trailing slash in standard browser Origin headers.
    if parsed.path == "/":
        raise WebAuthOriginError("Origin must not include trailing slash")
    if not parsed.netloc:
        raise WebAuthOriginError("Origin missing authority")

    host, port, is_ipv6 = _parse_host_and_port(parsed.netloc)
    effective_port = port if port is not None else _default_port_for_scheme(scheme)
    return scheme, host, effective_port, is_ipv6


def validate_origin_header(
    origin_header: str | None,
    *,
    allowed_origins: Iterable[str] | None = None,
    allowed_hosts: Iterable[str] | None = None,
    allowed_port: int | None = None,
    expected_scheme: str | None = None,
    method: str = "POST",
    is_websocket: bool = False,
    require_origin_for_unsafe: bool = True,
) -> str | None:
    """Validate an HTTP ``Origin`` header for unsafe methods and WebSocket upgrades.

    - Always rejects ``Origin: null``.
    - Requires a valid, matching ``Origin`` on unsafe HTTP methods
      (``POST``, ``PUT``, ``PATCH``, ``DELETE``, or any non-safe method) and
      on WebSocket upgrades when ``require_origin_for_unsafe=True``.
    - Checks scheme + host + effective port against ``allowed_origins`` and/or
      ``expected_scheme`` + ``allowed_hosts`` + ``allowed_port``.
    """
    norm_method = method.strip().upper() if isinstance(method, str) else ""
    if not norm_method:
        raise WebAuthOriginError("HTTP method must be non-empty")

    is_unsafe = is_websocket or (norm_method not in SAFE_HTTP_METHODS)

    if origin_header is None:
        if is_unsafe and require_origin_for_unsafe:
            raise WebAuthOriginError("Origin header is required for unsafe requests and WebSocket upgrades")
        return None

    stripped = origin_header.strip()
    if not stripped:
        raise WebAuthOriginError("empty Origin header is forbidden")
    if stripped.lower() == "null":
        raise WebAuthOriginError("null Origin is forbidden")

    try:
        req_scheme, req_host, req_port, is_ipv6 = _parse_origin_tuple(stripped)
    except WebAuthHostError as exc:
        raise WebAuthOriginError("invalid host in Origin header") from exc

    allowed_tuples: set[tuple[str, str, int]] = set()
    if allowed_origins:
        for raw_origin in allowed_origins:
            s, h, p, _ = _parse_origin_tuple(raw_origin.strip())
            allowed_tuples.add((s, h, p))

    if allowed_hosts:
        scheme_candidate = (expected_scheme or "http").strip().lower()
        if scheme_candidate == "ws":
            scheme_candidate = "http"
        elif scheme_candidate == "wss":
            scheme_candidate = "https"
        if scheme_candidate not in ("http", "https"):
            raise WebAuthConfigError("expected_scheme must be http, https, ws, or wss")
        for h, hp in _normalize_allowed_host_entries(allowed_hosts, allowed_port):
            effective_p = hp if hp is not None else _default_port_for_scheme(scheme_candidate)
            allowed_tuples.add((scheme_candidate, h, effective_p))

    if not allowed_tuples:
        raise WebAuthConfigError("at least one allowed origin or allowed host must be configured")

    if (req_scheme, req_host, req_port) not in allowed_tuples:
        raise WebAuthOriginError("Origin does not match allowed origins")

    formatted_host = f"[{req_host}]" if is_ipv6 else req_host
    default_p = _default_port_for_scheme(req_scheme)
    if req_port == default_p and f":{req_port}" not in stripped.rsplit("/", 1)[-1]:
        return f"{req_scheme}://{formatted_host}"
    return f"{req_scheme}://{formatted_host}:{req_port}"


@dataclass(frozen=True)
class WebAuthConfig:
    """Configuration for ``WebAuthGate``."""

    bind_host: str = "127.0.0.1"
    port: int | None = None
    allow_non_loopback: bool = False
    allowed_hosts: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()
    scheme: str = "http"
    cookie_name: str = DEFAULT_COOKIE_NAME
    bootstrap_ttl_seconds: float = DEFAULT_BOOTSTRAP_TTL_SECONDS
    session_ttl_seconds: float = DEFAULT_SESSION_TTL_SECONDS
    pairing_ttl_seconds: float = DEFAULT_PAIRING_TTL_SECONDS
    max_pending_pairings: int = DEFAULT_MAX_PENDING_PAIRINGS
    pairing_max_attempts: int = DEFAULT_PAIRING_MAX_ATTEMPTS
    pairing_lockout_seconds: float = DEFAULT_PAIRING_LOCKOUT_SECONDS
    pairing_storage_path: Path | None = None
    trusted_proxies: tuple[str, ...] = ()
    require_origin_for_unsafe: bool = True

    def __post_init__(self) -> None:
        canonical_bind = validate_web_bind_host(
            self.bind_host,
            allow_non_loopback=self.allow_non_loopback,
        )
        object.__setattr__(self, "bind_host", canonical_bind)

        if self.port is not None:
            if isinstance(self.port, bool) or not isinstance(self.port, int) or not (1 <= self.port <= 65535):
                raise WebAuthConfigError("port must be None or an integer between 1 and 65535")

        norm_scheme = self.scheme.strip().lower()
        if norm_scheme not in ("http", "https"):
            raise WebAuthConfigError("scheme must be 'http' or 'https'")
        object.__setattr__(self, "scheme", norm_scheme)

        _parse_trusted_proxy_networks(self.trusted_proxies)

        if not self.allowed_hosts:
            object.__setattr__(self, "allowed_hosts", (canonical_bind,))
        else:
            object.__setattr__(self, "allowed_hosts", tuple(self.allowed_hosts))

        object.__setattr__(self, "allowed_origins", tuple(self.allowed_origins))
        object.__setattr__(self, "trusted_proxies", tuple(self.trusted_proxies))


@dataclass(frozen=True)
class AuthDecision:
    """Authorization outcome returned by ``WebAuthGate.authorize_request``."""

    allowed: bool
    status_code: int
    reason: str
    error_code: str | None = None
    host: str | None = None
    origin: str | None = None
    is_https: bool = False
    session: SessionClaims | None = None


class WebAuthGate:
    """Unified authentication, pairing, cookie, and Host/Origin fence facade."""

    def __init__(
        self,
        config: WebAuthConfig | None = None,
        *,
        signing_key: bytes | str | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.config = config or WebAuthConfig()
        self._clock = clock or time.time
        self._signing_key = (
            _coerce_key_bytes(signing_key)
            if signing_key is not None
            else secrets.token_bytes(32)
        )
        self.bootstrap_store = BootstrapTokenStore(
            signing_key=self._signing_key,
            default_ttl_seconds=self.config.bootstrap_ttl_seconds,
            clock=self._clock,
        )
        self.pairing_store = PairingStore(
            storage_path=self.config.pairing_storage_path,
            default_ttl_seconds=self.config.pairing_ttl_seconds,
            max_pending=self.config.max_pending_pairings,
            max_attempts=self.config.pairing_max_attempts,
            lockout_seconds=self.config.pairing_lockout_seconds,
            clock=self._clock,
        )

    def _issue_session(
        self,
        *,
        subject: str,
        claims: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        scheme: str | None = None,
        remote_addr: str | None = None,
        is_https: bool = False,
        session_ttl_seconds: float | None = None,
    ) -> SessionIssueResult:
        ttl = (
            self.config.session_ttl_seconds
            if session_ttl_seconds is None
            else float(session_ttl_seconds)
        )
        now = float(self._clock())
        sid = secrets.token_urlsafe(18)
        cookie_val = sign_session_cookie(
            self._signing_key,
            session_id=sid,
            ttl_seconds=ttl,
            now=now,
            subject=subject,
            claims=claims,
        )
        effective_scheme = scheme if scheme is not None else self.config.scheme
        secure = is_request_https(
            scheme=effective_scheme,
            headers=headers,
            remote_addr=remote_addr,
            trusted_proxies=self.config.trusted_proxies,
            is_https=is_https,
        )
        set_cookie = format_set_cookie(
            cookie_val,
            cookie_name=self.config.cookie_name,
            max_age=int(ttl),
            path="/",
            same_site="Lax",
            http_only=True,
            secure=secure,
        )
        return SessionIssueResult(
            session_id=sid,
            cookie_name=self.config.cookie_name,
            cookie_value=cookie_val,
            set_cookie=set_cookie,
            headers=format_auth_headers(set_cookie),
            secure=secure,
            expires_at=now + ttl,
            subject=subject,
        )

    def issue_bootstrap_token(self, ttl_seconds: float | None = None) -> str:
        """Issue a single-use bootstrap token for initial browser authentication."""
        return self.bootstrap_store.issue_bootstrap_token(ttl_seconds=ttl_seconds)

    def exchange_bootstrap_token(
        self,
        token: str,
        *,
        headers: Mapping[str, str] | None = None,
        scheme: str | None = None,
        remote_addr: str | None = None,
        is_https: bool = False,
        session_ttl_seconds: float | None = None,
    ) -> SessionIssueResult:
        """Atomically burn *token* and mint a signed ``HttpOnly`` session cookie."""
        self.bootstrap_store.consume_bootstrap_token(token)
        return self._issue_session(
            subject="owner_bootstrap",
            headers=headers,
            scheme=scheme,
            remote_addr=remote_addr,
            is_https=is_https,
            session_ttl_seconds=session_ttl_seconds,
        )

    def create_pairing_code(
        self,
        *,
        ttl_seconds: float | None = None,
        label: str | None = None,
    ) -> PairingCodeInfo:
        """Create a short one-time pairing code for a second browser."""
        return self.pairing_store.create_pairing_code(ttl_seconds=ttl_seconds, label=label)

    def redeem_pairing_code(
        self,
        code: str,
        *,
        client_id: str | None = None,
        headers: Mapping[str, str] | None = None,
        scheme: str | None = None,
        remote_addr: str | None = None,
        is_https: bool = False,
        session_ttl_seconds: float | None = None,
    ) -> SessionIssueResult:
        """Redeem a pairing code and mint a signed ``HttpOnly`` session cookie."""
        redemption = self.pairing_store.redeem_pairing_code(code, client_id=client_id)
        claims = {"pairing_id": redemption.code_id}
        if redemption.label is not None:
            claims["device"] = redemption.label
        return self._issue_session(
            subject="paired_browser",
            claims=claims,
            headers=headers,
            scheme=scheme,
            remote_addr=remote_addr,
            is_https=is_https,
            session_ttl_seconds=session_ttl_seconds,
        )

    def verify_session_cookie(self, cookie_value: str) -> SessionClaims:
        """Verify a raw signed cookie value against the gate's signing key."""
        return verify_session_cookie(cookie_value, self._signing_key, now=float(self._clock()))

    def format_clear_cookie(
        self,
        *,
        headers: Mapping[str, str] | None = None,
        scheme: str | None = None,
        remote_addr: str | None = None,
        is_https: bool = False,
    ) -> str:
        """Format a ``Set-Cookie`` header that clears the session cookie."""
        effective_scheme = scheme if scheme is not None else self.config.scheme
        return format_set_cookie(
            "",
            cookie_name=self.config.cookie_name,
            max_age=0,
            path="/",
            same_site="Lax",
            http_only=True,
            scheme=effective_scheme,
            headers=headers,
            remote_addr=remote_addr,
            trusted_proxies=self.config.trusted_proxies,
            is_https=is_https,
        )

    def validate_host_header(
        self,
        host_header: str | None,
        *,
        scheme: str | None = None,
    ) -> str:
        """Validate ``Host`` against the gate's configured hosts and port."""
        return validate_host_header(
            host_header,
            allowed_hosts=self.config.allowed_hosts,
            allowed_port=self.config.port,
            scheme=scheme if scheme is not None else self.config.scheme,
        )

    def validate_origin_header(
        self,
        origin_header: str | None,
        *,
        method: str = "GET",
        is_websocket: bool = False,
        scheme: str | None = None,
    ) -> str | None:
        """Validate ``Origin`` against the gate's configured scheme, hosts, and port."""
        explicit_origins = self.config.allowed_origins or None
        return validate_origin_header(
            origin_header,
            allowed_origins=explicit_origins,
            allowed_hosts=None if explicit_origins else self.config.allowed_hosts,
            allowed_port=None if explicit_origins else self.config.port,
            expected_scheme=scheme if scheme is not None else self.config.scheme,
            method=method,
            is_websocket=is_websocket,
            require_origin_for_unsafe=self.config.require_origin_for_unsafe,
        )

    def authorize_request(
        self,
        *,
        method: str,
        headers: Mapping[str, str],
        scheme: str | None = None,
        remote_addr: str | None = None,
        is_websocket: bool = False,
        is_https: bool = False,
        require_session: bool = True,
    ) -> AuthDecision:
        """Run Host fence, Origin fence, and optional session cookie verification."""
        effective_scheme = scheme if scheme is not None else self.config.scheme
        request_https = is_request_https(
            scheme=effective_scheme,
            headers=headers,
            remote_addr=remote_addr,
            trusted_proxies=self.config.trusted_proxies,
            is_https=is_https,
        )
        fence_scheme = "https" if request_https else effective_scheme

        try:
            host_header = _get_header_ci(headers, "host")
            validated_host = self.validate_host_header(host_header, scheme=fence_scheme)
        except WebAuthFenceError as exc:
            return AuthDecision(
                allowed=False,
                status_code=403,
                reason=str(exc),
                error_code=exc.code,
                is_https=request_https,
            )

        try:
            upgrade_header = _get_header_ci(headers, "upgrade")
            ws_upgrade = is_websocket or (
                isinstance(upgrade_header, str) and upgrade_header.strip().lower() == "websocket"
            )
            origin_header = _get_header_ci(headers, "origin")
            validated_origin = self.validate_origin_header(
                origin_header,
                method=method,
                is_websocket=ws_upgrade,
                scheme=fence_scheme,
            )
        except WebAuthFenceError as exc:
            return AuthDecision(
                allowed=False,
                status_code=403,
                reason=str(exc),
                error_code=exc.code,
                host=validated_host,
                is_https=request_https,
            )

        session: SessionClaims | None = None
        if require_session:
            try:
                cookie_header = _get_header_ci(headers, "cookie")
            except WebAuthFenceError as exc:
                return AuthDecision(
                    allowed=False,
                    status_code=400,
                    reason=str(exc),
                    error_code=exc.code,
                    host=validated_host,
                    origin=validated_origin,
                    is_https=request_https,
                )
            cookie_val = extract_cookie_from_header(cookie_header, self.config.cookie_name)
            if not cookie_val:
                return AuthDecision(
                    allowed=False,
                    status_code=401,
                    reason="missing session cookie",
                    error_code="missing_session",
                    host=validated_host,
                    origin=validated_origin,
                    is_https=request_https,
                )
            try:
                session = self.verify_session_cookie(cookie_val)
            except WebAuthTokenError as exc:
                return AuthDecision(
                    allowed=False,
                    status_code=401,
                    reason=str(exc),
                    error_code=exc.code,
                    host=validated_host,
                    origin=validated_origin,
                    is_https=request_https,
                )

        return AuthDecision(
            allowed=True,
            status_code=200,
            reason="ok",
            host=validated_host,
            origin=validated_origin,
            is_https=request_https,
            session=session,
        )

    def diagnostics(self) -> dict[str, Any]:
        """Return strictly non-secret diagnostic state for observability."""
        return {
            "bind_host": self.config.bind_host,
            "port": self.config.port,
            "allow_non_loopback": self.config.allow_non_loopback,
            "scheme": self.config.scheme,
            "cookie_name": self.config.cookie_name,
            **self.bootstrap_store.diagnostics(),
            **self.pairing_store.diagnostics(),
        }

    def __repr__(self) -> str:
        return (
            f"WebAuthGate(bind_host={self.config.bind_host!r}, "
            f"port={self.config.port!r}, scheme={self.config.scheme!r})"
        )


__all__ = [
    "AuthDecision",
    "BootstrapTokenStore",
    "DEFAULT_BOOTSTRAP_TTL_SECONDS",
    "DEFAULT_COOKIE_NAME",
    "DEFAULT_MAX_PENDING_BOOTSTRAP",
    "DEFAULT_MAX_PENDING_PAIRINGS",
    "DEFAULT_PAIRING_LOCKOUT_SECONDS",
    "DEFAULT_PAIRING_MAX_ATTEMPTS",
    "DEFAULT_PAIRING_TTL_SECONDS",
    "DEFAULT_SESSION_TTL_SECONDS",
    "PairingCodeInfo",
    "PairingLimitError",
    "PairingRateLimitedError",
    "PairingRedemption",
    "PairingStore",
    "SAFE_HTTP_METHODS",
    "SessionClaims",
    "SessionIssueResult",
    "UNSAFE_HTTP_METHODS",
    "WebAuthConfig",
    "WebAuthConfigError",
    "WebAuthError",
    "WebAuthFenceError",
    "WebAuthGate",
    "WebAuthHostError",
    "WebAuthOriginError",
    "WebAuthPairingError",
    "WebAuthTokenError",
    "extract_cookie_from_header",
    "format_auth_headers",
    "format_set_cookie",
    "is_loopback_host",
    "is_request_https",
    "is_trusted_proxy",
    "sign_session_cookie",
    "validate_host_header",
    "validate_origin_header",
    "validate_web_bind_host",
    "verify_session_cookie",
]
