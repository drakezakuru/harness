"""Network gate & SSRF / redirect / DNS-rebinding protection (SAF-05, SEC-12 / N5, D14, D22)."""

from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from harness.atomic_write import atomic_write_text
from harness.port import ToolError

NetworkScope = Literal["allow_once", "allow_session", "allow_project", "deny"]
PROJECT_GRANT_TTL_S = 7 * 86400  # D22: 7 days
MAX_REDIRECTS = 5

_METADATA_IPS = frozenset({
    "169.254.169.254",
    "169.254.170.2",
    "fd00:ec2::254",
})


class NetworkDeniedError(ToolError):
    """Raised when network access is denied by gate or SSRF policy."""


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


def resolve_and_validate_public_ip(
    url: str,
    *,
    allow_loopback: bool = False,
    resolver: Any = None,
) -> tuple[urllib.parse.SplitResult, str]:
    """Resolve hostname once and validate that every returned IP is public (or loopback if explicitly enabled).

    Returns `(parsed_url, selected_ip_str)` so callers connect directly to the validated IP (anti-rebinding).
    """
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise NetworkDeniedError("разрешены только адреса http и https")
    if parts.username or parts.password:
        raise NetworkDeniedError("учётные данные в URL запрещены")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    getaddr = resolver or socket.getaddrinfo
    try:
        infos = getaddr(parts.hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise NetworkDeniedError(f"адрес не разрешается: {parts.hostname}") from exc
    if not infos:
        raise NetworkDeniedError(f"адрес не разрешается: {parts.hostname}")

    chosen_ip: str | None = None
    for info in infos:
        raw_ip = info[4][0].split("%", 1)[0]
        ip = ipaddress.ip_address(raw_ip)
        if allow_loopback and ip.is_loopback and str(ip) not in _METADATA_IPS:
            if chosen_ip is None:
                chosen_ip = raw_ip
            continue
        if _is_forbidden_ip(ip):
            raise NetworkDeniedError(f"адрес указывает на внутреннюю/запрещённую сеть: {parts.hostname}")
        if chosen_ip is None:
            chosen_ip = raw_ip
    if chosen_ip is None:
        raise NetworkDeniedError(f"нет допустимого IP для {parts.hostname}")
    return parts, chosen_ip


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
    ) -> None:
        self._app_data_dir = Path(app_data_dir) if app_data_dir else None
        self._folder_token = folder_token
        self._enabled = enabled
        self._ask_fn = ask_fn
        self._clock = clock or time.time
        # S134-08: a host-run local MCP endpoint may be loopback; the default
        # stays "no loopback" and the owner opts in explicitly.
        self._allow_loopback = bool(allow_loopback)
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
        parts, ip_str = resolve_and_validate_public_ip(url, allow_loopback=self._allow_loopback)
        host = (parts.hostname or "").casefold()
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
    initial_origin = urllib.parse.urlsplit(url)
    for hop in range(MAX_REDIRECTS + 1):
        if gate is not None:
            pinned_ip = gate.authorize(current_url, action="web_fetch")
        else:
            _, pinned_ip = resolve_and_validate_public_ip(current_url, resolver=resolver)
        parts = urllib.parse.urlsplit(current_url)
        if not allow_cross_origin_redirect and hop > 0:
            if (parts.scheme, parts.netloc) != (initial_origin.scheme, initial_origin.netloc):
                raise NetworkDeniedError("cross-origin redirect запрещён")

        port = parts.port or (443 if parts.scheme == "https" else 80)
        path_q = parts.path or "/"
        if parts.query:
            path_q += f"?{parts.query}"
        req_headers = {"Host": parts.netloc, "User-Agent": "harness/0.1", **(headers or {})}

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
