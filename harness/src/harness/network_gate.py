"""Network gate & SSRF / redirect / DNS-rebinding protection (SAF-05, SEC-12 / N5, D14, D22)."""

from __future__ import annotations

import http.client
import ipaddress
import json
import math
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from harness.atomic_write import atomic_write_text
from harness.port import ToolError

NetworkScope = Literal["allow_once", "allow_session", "allow_project", "deny"]
NetworkMode = Literal["deny", "allowlist", "allow"]
NETWORK_MODES = frozenset({"deny", "allowlist", "allow"})
_MODE_RANK: dict[str, int] = {"deny": 0, "allowlist": 1, "allow": 2}

PROJECT_GRANT_TTL_S = 7 * 86400  # D22: 7 days
MAX_REDIRECTS = 5
DEFAULT_MAX_QUERY_LENGTH = 512
DEFAULT_ENTROPY_THRESHOLD = 4.5
DEFAULT_MIN_ENTROPY_VALUE_LEN = 20

_METADATA_IPS = frozenset({
    "169.254.169.254",
    "169.254.170.2",
    "fd00:ec2::254",
})

_HEX_PART_RE = re.compile(r"^0[xX][0-9a-fA-F]+$")
_OCT_PART_RE = re.compile(r"^0[0-7]+$")
_DEC_PART_RE = re.compile(r"^(?:0|[1-9][0-9]*)$")


class NetworkDeniedError(ToolError):
    """Raised when network access is denied by gate or SSRF policy."""


class NetworkPolicyScopeError(NetworkDeniedError):
    """Raised when a project-level network policy attempts to weaken or widen global policy."""


def _normalize_host_entry(host: str) -> str:
    if not isinstance(host, str):
        raise ValueError(f"invalid host entry: {host!r}")
    cleaned = host.strip().casefold()
    if (
        not cleaned
        or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned)
        or "://" in cleaned
        or "/" in cleaned
        or "@" in cleaned
    ):
        raise ValueError(f"invalid host entry: {host!r}")
    return cleaned


@dataclass(frozen=True)
class NetworkPolicy:
    """Network access policy (`H08-S02-09`): mode + normalized allowed host set."""

    mode: NetworkMode = "deny"
    allowed_hosts: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.mode not in NETWORK_MODES:
            raise ValueError(f"unknown network policy mode: {self.mode!r}")
        normalized = tuple(sorted({_normalize_host_entry(h) for h in self.allowed_hosts}))
        object.__setattr__(self, "allowed_hosts", normalized)

    def as_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "allowed_hosts": list(self.allowed_hosts)}


def scope_network_policy(
    global_policy: NetworkPolicy,
    project_policy: NetworkPolicy | None,
    *,
    fail_closed: bool = True,
) -> NetworkPolicy:
    """Enforce local scoping of project network policy against global policy (`H08-S02-09`).

    Rules:
    * A project policy can NEVER weaken a global ``deny`` (or ``allowlist``) mode.
    * A project policy can NEVER widen ``allowed_hosts`` beyond the globally trusted host list
      (intersection only).
    * When ``fail_closed=True`` (default), any weakening or widening attempt raises
      :class:`NetworkPolicyScopeError`. When ``fail_closed=False``, the effective policy is
      clamped to the strictest mode and host intersection.
    """
    if project_policy is None:
        return global_policy

    g_rank = _MODE_RANK[global_policy.mode]
    p_rank = _MODE_RANK[project_policy.mode]

    if p_rank > g_rank:
        if fail_closed:
            raise NetworkPolicyScopeError(
                f"project network policy cannot weaken global mode "
                f"{global_policy.mode!r} to {project_policy.mode!r}"
            )
        effective_mode: NetworkMode = global_policy.mode
    else:
        effective_mode = project_policy.mode

    g_hosts = frozenset(global_policy.allowed_hosts)
    p_hosts = frozenset(project_policy.allowed_hosts)

    # Check host widening whenever global policy defines a restricted host set (deny/allowlist,
    # or allow with an explicit global allowlist).
    global_constrains_hosts = global_policy.mode != "allow" or bool(g_hosts)
    if global_constrains_hosts:
        widened = p_hosts - g_hosts
        if widened and fail_closed:
            raise NetworkPolicyScopeError(
                f"project network policy cannot widen allowed_hosts beyond global policy: "
                f"{', '.join(sorted(widened))}"
            )

    if effective_mode == "deny":
        return NetworkPolicy(mode="deny", allowed_hosts=())

    if effective_mode == "allowlist":
        if global_constrains_hosts:
            effective_hosts = tuple(sorted(g_hosts & p_hosts))
        else:
            effective_hosts = tuple(sorted(p_hosts))
        return NetworkPolicy(mode="allowlist", allowed_hosts=effective_hosts)

    # effective_mode == "allow" (only possible when both global and project are "allow")
    if g_hosts and p_hosts:
        effective_hosts = tuple(sorted(g_hosts & p_hosts))
    elif g_hosts:
        effective_hosts = tuple(sorted(g_hosts))
    else:
        effective_hosts = tuple(sorted(p_hosts))
    return NetworkPolicy(mode="allow", allowed_hosts=effective_hosts)


def _parse_ipv4_part(part: str) -> int | None:
    if _HEX_PART_RE.fullmatch(part):
        return int(part, 16)
    if _OCT_PART_RE.fullmatch(part):
        return int(part, 8)
    if _DEC_PART_RE.fullmatch(part):
        return int(part, 10)
    return None


def unwrap_noncanonical_ipv4(host: str) -> ipaddress.IPv4Address | None:
    """Unwrap non-canonical IPv4 literals (hex, octal, integer, shorthand) to canonical IPv4Address.

    Handles POSIX ``inet_aton`` / WHATWG URL IPv4 forms such as:
    * hex: ``0x7f000001``, ``0x7f.0.0.1``
    * octal: ``0177.0.0.1``, ``017700000001``
    * decimal integer: ``2130706433``
    * shorthand: ``127.1``, ``127.0.1``, ``169.254.43518``
    * trailing dot variants: ``127.0.0.1.``, ``0x7f000001.``

    Returns ``None`` if ``host`` is not a numeric IPv4 literal.
    """
    if not isinstance(host, str):
        return None
    raw = host.strip()
    if raw.endswith("."):
        raw = raw[:-1]
    if not raw or ":" in raw:
        return None
    parts = raw.split(".")
    if not 1 <= len(parts) <= 4 or any(not p for p in parts):
        return None

    nums: list[int] = []
    for part in parts:
        val = _parse_ipv4_part(part)
        if val is None or val < 0:
            return None
        nums.append(val)

    count = len(nums)
    if count == 1:
        if nums[0] > 0xFFFFFFFF:
            return None
        addr_int = nums[0]
    elif count == 2:
        if nums[0] > 0xFF or nums[1] > 0xFFFFFF:
            return None
        addr_int = (nums[0] << 24) | nums[1]
    elif count == 3:
        if nums[0] > 0xFF or nums[1] > 0xFF or nums[2] > 0xFFFF:
            return None
        addr_int = (nums[0] << 24) | (nums[1] << 16) | nums[2]
    else:
        if any(n > 0xFF for n in nums):
            return None
        addr_int = (nums[0] << 24) | (nums[1] << 16) | (nums[2] << 8) | nums[3]
    return ipaddress.IPv4Address(addr_int)


def _is_forbidden_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if str(ip) in _METADATA_IPS:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_forbidden_ip(ip.ipv4_mapped)
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def _validate_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    hostname: str,
    *,
    allow_loopback: bool = False,
) -> str:
    if allow_loopback and ip.is_loopback and str(ip) not in _METADATA_IPS:
        return str(ip)
    if _is_forbidden_ip(ip):
        raise NetworkDeniedError(f"адрес указывает на внутреннюю/запрещённую сеть: {hostname}")
    return str(ip)


def parse_origin(url: str) -> tuple[str, str, int]:
    """Parse exact ``(scheme, host, port)`` origin from an HTTP(S) URL (`H08-S04-12`)."""
    parts = urllib.parse.urlsplit(url)
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https") or not parts.hostname:
        raise NetworkDeniedError("разрешены только адреса http и https")
    if parts.username or parts.password:
        raise NetworkDeniedError("учётные данные в URL запрещены")
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise NetworkDeniedError(f"некорректный порт в URL: {url}") from exc
    return (scheme, parts.hostname.casefold(), int(port))


def format_origin(origin: tuple[str, str, int]) -> str:
    """Format canonical origin key ``scheme://host:port``."""
    scheme, host, port = origin
    host_fmt = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"{scheme}://{host_fmt}:{port}"


@dataclass(frozen=True)
class PinnedEndpoint:
    """Validated DNS-pinned endpoint (`H08-S04-12`): connect to ``pinned_ip`` with ``host_header`` / SNI."""

    scheme: str
    hostname: str
    host_header: str
    pinned_ip: str
    port: int
    origin: tuple[str, str, int]
    all_ips: tuple[str, ...] = ()

    @property
    def sni_hostname(self) -> str:
        return self.hostname

    def as_dict(self) -> dict[str, Any]:
        return {
            "scheme": self.scheme,
            "hostname": self.hostname,
            "host_header": self.host_header,
            "pinned_ip": self.pinned_ip,
            "port": self.port,
            "origin": format_origin(self.origin),
            "all_ips": list(self.all_ips),
        }


def resolve_and_pin_host(
    url: str,
    *,
    allow_loopback: bool = False,
    resolver: Any = None,
) -> PinnedEndpoint:
    """Resolve hostname once, unwrap non-canonical IPv4 literals, validate all IPs, and pin endpoint (`H08-S04-12`)."""
    parts = urllib.parse.urlsplit(url)
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https") or not parts.hostname:
        raise NetworkDeniedError("разрешены только адреса http и https")
    if parts.username or parts.password:
        raise NetworkDeniedError("учётные данные в URL запрещены")
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise NetworkDeniedError(f"некорректный порт в URL: {url}") from exc

    hostname = parts.hostname
    host_lower = hostname.casefold()
    origin = (scheme, host_lower, int(port))

    # H08-S04-12: unwrap non-canonical IPv4 literals (hex, octal, decimal int, shorthand)
    # BEFORE DNS resolution or private/loopback/metadata checks.
    unwrapped_v4 = unwrap_noncanonical_ipv4(hostname)
    if unwrapped_v4 is not None:
        validated = _validate_ip(unwrapped_v4, hostname, allow_loopback=allow_loopback)
        return PinnedEndpoint(
            scheme=scheme,
            hostname=host_lower,
            host_header=parts.netloc,
            pinned_ip=validated,
            port=int(port),
            origin=origin,
            all_ips=(validated,),
        )

    # Also catch direct IPv6 literals (including ::ffff: mapped forms) before DNS.
    try:
        literal_ip = ipaddress.ip_address(hostname.split("%", 1)[0])
    except ValueError:
        literal_ip = None
    if literal_ip is not None:
        validated = _validate_ip(literal_ip, hostname, allow_loopback=allow_loopback)
        return PinnedEndpoint(
            scheme=scheme,
            hostname=host_lower,
            host_header=parts.netloc,
            pinned_ip=validated,
            port=int(port),
            origin=origin,
            all_ips=(validated,),
        )

    getaddr = resolver or socket.getaddrinfo
    try:
        infos = getaddr(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise NetworkDeniedError(f"адрес не разрешается: {hostname}") from exc
    if not infos:
        raise NetworkDeniedError(f"адрес не разрешается: {hostname}")

    validated_ips: list[str] = []
    for info in infos:
        raw_ip = info[4][0].split("%", 1)[0]
        ip = ipaddress.ip_address(raw_ip)
        validated = _validate_ip(ip, hostname, allow_loopback=allow_loopback)
        if validated not in validated_ips:
            validated_ips.append(validated)
    if not validated_ips:
        raise NetworkDeniedError(f"нет допустимого IP для {hostname}")
    return PinnedEndpoint(
        scheme=scheme,
        hostname=host_lower,
        host_header=parts.netloc,
        pinned_ip=validated_ips[0],
        port=int(port),
        origin=origin,
        all_ips=tuple(validated_ips),
    )


def resolve_and_validate_public_ip(
    url: str,
    *,
    allow_loopback: bool = False,
    resolver: Any = None,
) -> tuple[urllib.parse.SplitResult, str]:
    """Resolve hostname once and validate that every returned IP is public (or loopback if explicitly enabled).

    Returns `(parsed_url, selected_ip_str)` so callers connect directly to the validated IP (anti-rebinding).
    """
    endpoint = resolve_and_pin_host(url, allow_loopback=allow_loopback, resolver=resolver)
    return urllib.parse.urlsplit(url), endpoint.pinned_ip


# ===========================================================================
# H08-S04-12: Per-origin approval policy & query-string exfiltration guard
# ===========================================================================


@dataclass(frozen=True)
class OriginApprovalDecision:
    """Result of checking a URL against :class:`OriginApprovalPolicy`."""

    allowed: bool
    origin: tuple[str, str, int]
    origin_key: str
    scope: NetworkScope
    reason: str = ""
    expires_at: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "origin": self.origin_key,
            "scope": self.scope,
            "reason": self.reason,
            "expires_at": self.expires_at,
        }


class OriginApprovalPolicy:
    """Per-origin approval store binding network approvals to exact ``(scheme, host, port)`` (`H08-S04-12`)."""

    def __init__(
        self,
        *,
        store_path: Path | None = None,
        clock: Any = None,
        initial_origins: Iterable[str] = (),
    ) -> None:
        self._store_path = Path(store_path) if store_path is not None else None
        self._clock = clock or time.time
        self._session_origins: set[tuple[str, str, int]] = set()
        self._once_origins: dict[tuple[str, str, int], int] = {}
        self._project_origins: dict[tuple[str, str, int], float] = {}
        self._load()
        for item in initial_origins:
            self.grant(item, "allow_session")

    @staticmethod
    def _coerce_origin(url_or_origin: str | tuple[str, str, int]) -> tuple[str, str, int]:
        if isinstance(url_or_origin, tuple) and len(url_or_origin) == 3:
            scheme, host, port = url_or_origin
            scheme_l = str(scheme).lower()
            host_l = str(host).strip().casefold()
            port_i = int(port)
            if scheme_l not in ("http", "https") or not host_l or not 1 <= port_i <= 65535:
                raise NetworkDeniedError(f"некорректный origin: {url_or_origin!r}")
            return (scheme_l, host_l, port_i)
        if isinstance(url_or_origin, str):
            return parse_origin(url_or_origin)
        raise NetworkDeniedError(f"некорректный origin: {url_or_origin!r}")

    def _load(self) -> None:
        if self._store_path is None or not self._store_path.is_file():
            return
        try:
            data = json.loads(self._store_path.read_text(encoding="utf-8"))
            now = self._clock()
            loaded: dict[tuple[str, str, int], float] = {}
            for raw_origin, exp in (data.get("origins") or {}).items():
                exp_f = float(exp)
                if exp_f > now:
                    loaded[parse_origin(str(raw_origin))] = exp_f
            self._project_origins = loaded
        except (OSError, ValueError, TypeError, json.JSONDecodeError, NetworkDeniedError):
            self._project_origins = {}

    def _save(self) -> None:
        if self._store_path is None:
            return
        now = self._clock()
        live = {k: v for k, v in self._project_origins.items() if v > now}
        self._project_origins = live
        serialized = {format_origin(k): v for k, v in sorted(live.items())}
        atomic_write_text(
            self._store_path,
            json.dumps({"origins": serialized}, ensure_ascii=False, indent=2) + "\n",
            mode=0o600,
            create_parents=True,
        )

    def grant(
        self,
        url_or_origin: str | tuple[str, str, int],
        scope: NetworkScope = "allow_session",
        *,
        ttl_s: float = PROJECT_GRANT_TTL_S,
    ) -> tuple[str, str, int]:
        origin = self._coerce_origin(url_or_origin)
        if scope == "deny":
            self.revoke(origin)
        elif scope == "allow_once":
            self._once_origins[origin] = self._once_origins.get(origin, 0) + 1
        elif scope == "allow_session":
            self._session_origins.add(origin)
        elif scope == "allow_project":
            self._project_origins[origin] = float(self._clock()) + float(ttl_s)
            self._save()
        else:
            raise ValueError(f"unknown network scope: {scope!r}")
        return origin

    def revoke(self, url_or_origin: str | tuple[str, str, int]) -> None:
        origin = self._coerce_origin(url_or_origin)
        self._session_origins.discard(origin)
        self._once_origins.pop(origin, None)
        if origin in self._project_origins:
            self._project_origins.pop(origin, None)
            self._save()

    def revoke_all(self) -> None:
        self._session_origins.clear()
        self._once_origins.clear()
        self._project_origins.clear()
        if self._store_path is not None and self._store_path.exists():
            self._store_path.unlink()

    def check(self, url: str, *, consume_once: bool = True) -> OriginApprovalDecision:
        origin = parse_origin(url)
        key = format_origin(origin)
        if origin in self._session_origins:
            return OriginApprovalDecision(
                allowed=True, origin=origin, origin_key=key, scope="allow_session", reason="origin_session_approved"
            )
        now = float(self._clock())
        exp = self._project_origins.get(origin)
        if exp is not None and exp > now:
            return OriginApprovalDecision(
                allowed=True,
                origin=origin,
                origin_key=key,
                scope="allow_project",
                reason="origin_project_approved",
                expires_at=exp,
            )
        once_count = self._once_origins.get(origin, 0)
        if once_count > 0:
            if consume_once:
                if once_count <= 1:
                    self._once_origins.pop(origin, None)
                else:
                    self._once_origins[origin] = once_count - 1
            return OriginApprovalDecision(
                allowed=True, origin=origin, origin_key=key, scope="allow_once", reason="origin_once_approved"
            )
        return OriginApprovalDecision(
            allowed=False, origin=origin, origin_key=key, scope="deny", reason="origin_not_approved"
        )

    def is_approved(self, url: str) -> bool:
        return self.check(url, consume_once=False).allowed


def check_origin_approval(
    policy: OriginApprovalPolicy,
    url: str,
    *,
    consume_once: bool = True,
) -> OriginApprovalDecision:
    """Check whether ``url``'s exact ``(scheme, host, port)`` origin is approved (`H08-S04-12`)."""
    return policy.check(url, consume_once=consume_once)


def shannon_entropy(text: str) -> float:
    """Compute Shannon entropy in bits per character (pure stdlib)."""
    if not text:
        return 0.0
    counts = Counter(text)
    length = len(text)
    return -sum((count / length) * math.log2(count / length) for count in counts.values())


@dataclass(frozen=True)
class QueryExfiltrationFinding:
    """Structured warning/denial for high-entropy or oversized URL query strings (`H08-S04-12`)."""

    flagged: bool
    action: Literal["allow", "warn", "deny"]
    reasons: tuple[str, ...]
    query_length: int
    max_entropy: float
    flagged_params: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "flagged": self.flagged,
            "action": self.action,
            "reasons": list(self.reasons),
            "query_length": self.query_length,
            "max_entropy": round(self.max_entropy, 4),
            "flagged_params": list(self.flagged_params),
        }


def inspect_query_exfiltration(
    url: str,
    *,
    max_query_length: int = DEFAULT_MAX_QUERY_LENGTH,
    entropy_threshold: float = DEFAULT_ENTROPY_THRESHOLD,
    min_value_length: int = DEFAULT_MIN_ENTROPY_VALUE_LEN,
    deny: bool = False,
) -> QueryExfiltrationFinding:
    """Detect high-entropy or oversized query strings that may indicate secret exfiltration (`H08-S04-12`)."""
    parts = urllib.parse.urlsplit(url)
    query = parts.query or ""
    if not query:
        return QueryExfiltrationFinding(
            flagged=False,
            action="allow",
            reasons=(),
            query_length=0,
            max_entropy=0.0,
            flagged_params=(),
        )

    reasons: list[str] = []
    flagged_params: list[str] = []
    max_ent = 0.0

    if len(query) > max_query_length:
        reasons.append("oversized_query")

    for key, value in urllib.parse.parse_qsl(query, keep_blank_values=True):
        ent = shannon_entropy(value)
        if ent > max_ent:
            max_ent = ent
        if len(value) >= min_value_length and ent >= entropy_threshold:
            if key not in flagged_params:
                flagged_params.append(key)
            reasons.append(f"high_entropy_param:{key}" if key else "high_entropy_param")

    if not flagged_params and len(query) >= min_value_length:
        raw_ent = shannon_entropy(query)
        if raw_ent > max_ent:
            max_ent = raw_ent
        if raw_ent >= entropy_threshold:
            reasons.append("high_entropy_query")

    flagged = bool(reasons)
    action: Literal["allow", "warn", "deny"] = ("deny" if deny else "warn") if flagged else "allow"
    return QueryExfiltrationFinding(
        flagged=flagged,
        action=action,
        reasons=tuple(reasons),
        query_length=len(query),
        max_entropy=max_ent,
        flagged_params=tuple(flagged_params),
    )


def enforce_query_exfiltration(
    url: str,
    *,
    max_query_length: int = DEFAULT_MAX_QUERY_LENGTH,
    entropy_threshold: float = DEFAULT_ENTROPY_THRESHOLD,
    min_value_length: int = DEFAULT_MIN_ENTROPY_VALUE_LEN,
    deny: bool = True,
) -> QueryExfiltrationFinding:
    """Inspect query string and raise :class:`NetworkDeniedError` if flagged and ``deny=True``."""
    finding = inspect_query_exfiltration(
        url,
        max_query_length=max_query_length,
        entropy_threshold=entropy_threshold,
        min_value_length=min_value_length,
        deny=deny,
    )
    if finding.flagged and deny:
        raise NetworkDeniedError(
            f"подозрительная строка запроса (возможная утечка секрета): {', '.join(finding.reasons)}"
        )
    return finding


@dataclass
class NetworkDecision:
    allowed: bool
    scope: NetworkScope
    host: str
    expires_at: float | None = None


class NetworkGate:
    """Default-deny network gate with 4-scope permissions (D14, D22)."""

    def __init__(
        self,
        *,
        app_data_dir: Path | None = None,
        folder_token: str | None = None,
        enabled: bool = True,
        ask_fn: Any = None,
        clock: Any = None,
        allow_loopback: bool = False,
        policy: NetworkPolicy | None = None,
        origin_policy: OriginApprovalPolicy | None = None,
        deny_suspicious_query: bool = False,
        max_query_length: int = DEFAULT_MAX_QUERY_LENGTH,
        entropy_threshold: float = DEFAULT_ENTROPY_THRESHOLD,
    ) -> None:
        self._app_data_dir = Path(app_data_dir) if app_data_dir else None
        self._folder_token = folder_token
        self._enabled = enabled
        self._ask_fn = ask_fn
        self._clock = clock or time.time
        # S134-08: a host-run local MCP endpoint may be loopback; the default
        # stays "no loopback" and the owner opts in explicitly.
        self._allow_loopback = bool(allow_loopback)
        self._policy = policy
        self._origin_policy = origin_policy
        self._deny_suspicious_query = bool(deny_suspicious_query)
        self._max_query_length = int(max_query_length)
        self._entropy_threshold = float(entropy_threshold)
        self.last_query_finding: QueryExfiltrationFinding | None = None
        self._session_hosts: set[str] = set()
        self._project_grants: dict[str, float] = {}
        self._load_project_grants()

    def _grant_file(self) -> Path | None:
        if not self._app_data_dir or not self._folder_token:
            return None
        safe_tok = self._folder_token.replace(":", "_")
        return self._app_data_dir / "network-grants" / f"{safe_tok}.json"

    def _load_project_grants(self) -> None:
        gf = self._grant_file()
        if gf is None or not gf.is_file():
            return
        try:
            data = json.loads(gf.read_text(encoding="utf-8"))
            now = self._clock()
            self._project_grants = {
                str(k): float(v)
                for k, v in (data.get("hosts") or {}).items()
                if float(v) > now
            }
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            self._project_grants = {}

    def _save_project_grants(self) -> None:
        gf = self._grant_file()
        if gf is None:
            return
        now = self._clock()
        live = {k: v for k, v in self._project_grants.items() if v > now}
        self._project_grants = live
        atomic_write_text(
            gf,
            json.dumps({"folder_token": self._folder_token, "hosts": live}, ensure_ascii=False, indent=2) + "\n",
            mode=0o600,
            create_parents=True,
        )

    def revoke_project_grants(self) -> None:
        self._project_grants.clear()
        gf = self._grant_file()
        if gf is not None and gf.exists():
            gf.unlink()

    def grant(self, host: str, scope: NetworkScope) -> None:
        h = host.casefold()
        if scope == "deny":
            self._session_hosts.discard(h)
            self._project_grants.pop(h, None)
            self._save_project_grants()
        elif scope == "allow_session":
            self._session_hosts.add(h)
        elif scope == "allow_project":
            self._project_grants[h] = self._clock() + PROJECT_GRANT_TTL_S
            self._save_project_grants()

    def authorize(self, url: str, *, action: str = "network") -> str:
        """Check gate & resolve validated public IP; raises NetworkDeniedError on deny."""
        if not self._enabled:
            raise NetworkDeniedError("сетевой доступ в цикле отключён (network=denied)")
        if self._policy is not None and self._policy.mode == "deny":
            raise NetworkDeniedError("сетевой доступ запрещён политикой (network=deny)")

        # H08-S04-12: inspect query string for potential secret exfiltration.
        finding = inspect_query_exfiltration(
            url,
            max_query_length=self._max_query_length,
            entropy_threshold=self._entropy_threshold,
            deny=self._deny_suspicious_query,
        )
        self.last_query_finding = finding
        if finding.flagged and self._deny_suspicious_query:
            raise NetworkDeniedError(
                f"подозрительная строка запроса (возможная утечка секрета): {', '.join(finding.reasons)}"
            )

        endpoint = resolve_and_pin_host(url, allow_loopback=self._allow_loopback)
        ip_str = endpoint.pinned_ip
        host = endpoint.hostname

        if self._policy is not None and self._policy.mode == "allowlist":
            if host not in self._policy.allowed_hosts:
                raise NetworkDeniedError(f"хост {host} не входит в разрешённый список политики")

        if self._origin_policy is not None:
            origin_decision = check_origin_approval(self._origin_policy, url)
            if origin_decision.allowed:
                return ip_str
            if self._ask_fn is None:
                raise NetworkDeniedError(f"origin не одобрен (default-deny): {origin_decision.origin_key}")
            decision = self._ask_fn(action, url, origin_decision.origin_key)
            if decision in ("allow_once", "allow_session", "allow_project"):
                if decision in ("allow_session", "allow_project"):
                    self._origin_policy.grant(url, decision)
                return ip_str
            raise NetworkDeniedError(f"владелец отклонил сетевой доступ к {origin_decision.origin_key}")

        now = self._clock()
        if host in self._session_hosts:
            return ip_str
        exp = self._project_grants.get(host)
        if exp is not None and exp > now:
            return ip_str
        if self._ask_fn is None:
            raise NetworkDeniedError(f"сеть запрещена по умолчанию (default-deny) для {host}")
        decision = self._ask_fn(action, url, host)
        if decision in ("allow_once", "allow_session", "allow_project"):
            if decision in ("allow_session", "allow_project"):
                self.grant(host, decision)
            return ip_str
        raise NetworkDeniedError(f"владелец отклонил сетевой доступ к {host}")


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, pinned_ip: str, port: int | None = None, timeout: float = 20.0) -> None:
        super().__init__(host, port=port, timeout=timeout)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout, self.source_address)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, pinned_ip: str, port: int | None = None, timeout: float = 20.0,
                 context: ssl.SSLContext | None = None) -> None:
        super().__init__(host, port=port, timeout=timeout, context=context or ssl.create_default_context())
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._pinned_ip, self.port), self.timeout, self.source_address)
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)


def fetch_pinned_public_bytes(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 20.0,
    max_bytes: int = 2_000_000,
    gate: NetworkGate | None = None,
    allow_cross_origin_redirect: bool = True,
    resolver: Any = None,
) -> tuple[bytes, str]:
    """Fetch URL with pinned-IP connections and per-hop SSRF re-validation."""
    current_url = url
    previous_origin = parse_origin(url)
    forwarded = {k: v for k, v in (headers or {}).items() if k.casefold() != "host"}
    for hop in range(MAX_REDIRECTS + 1):
        origin = parse_origin(current_url)
        if origin != previous_origin:
            if not allow_cross_origin_redirect:
                raise NetworkDeniedError("cross-origin redirect запрещён")
            forwarded = {k: v for k, v in forwarded.items() if k.casefold() not in {
                "authorization", "proxy-authorization", "cookie",
            }}
        previous_origin = origin
        if gate is not None:
            pinned_ip = gate.authorize(current_url, action="web_fetch")
        else:
            _, pinned_ip = resolve_and_validate_public_ip(current_url, resolver=resolver)
        parts = urllib.parse.urlsplit(current_url)

        port = parts.port or (443 if parts.scheme == "https" else 80)
        path_q = parts.path or "/"
        if parts.query:
            path_q += f"?{parts.query}"
        req_headers = {"Host": parts.netloc, "User-Agent": "harness/0.1", **forwarded}

        conn: http.client.HTTPConnection
        if parts.scheme == "https":
            conn = _PinnedHTTPSConnection(parts.hostname or "", pinned_ip, port=port, timeout=timeout)
        else:
            conn = _PinnedHTTPConnection(parts.hostname or "", pinned_ip, port=port, timeout=timeout)
        try:
            conn.request("GET", path_q, headers=req_headers)
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.getheader("Location")
                if not loc:
                    raise NetworkDeniedError("редирект без Location")
                current_url = urllib.parse.urljoin(current_url, loc)
                continue
            if resp.status >= 400:
                raise urllib.error.HTTPError(current_url, resp.status, resp.reason, resp.headers, None)
            data = resp.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ToolError(f"ответ превысил лимит {max_bytes} байт")
            return data, current_url
        finally:
            conn.close()
    raise NetworkDeniedError("превышено число HTTP-редиректов")
