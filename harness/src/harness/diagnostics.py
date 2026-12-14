"""Host-only redacted `diagnostics.bundle` writer (`LIF-08`).

Writes ONLY outside `workspace`, never logs or preserves raw secrets, CLI paths,
or host environment variables, and sets atomic `0o600` file permissions.
"""

from __future__ import annotations

import json
import os
import socket
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .atomic_write import atomic_write_text
from .execution import (
    SANDBOX_COMPLETENESS_FULL,
    NamespaceStatus,
    SandboxBackendProfile,
    SandboxBoundaryReport,
    classify_sandbox_completeness,
    enforce_isolation_level,
    sandbox_enforcement_event,
    verify_sandbox_boundaries,
)
from .safety import redact

_FORBIDDEN_KEYS = frozenset({"cli_path", "executable", "argv", "env", "environ", "headers", "password", "token"})


def _sanitize_value(obj: Any) -> Any:
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if ks.lower() in _FORBIDDEN_KEYS:
                cleaned[ks] = "<redacted>"
            else:
                cleaned[ks] = _sanitize_value(v)
        return cleaned
    if isinstance(obj, (list, tuple)):
        return [_sanitize_value(v) for v in obj]
    return obj


def build_diagnostic_bundle(
    out_path: Path,
    *,
    workspace: Path,
    session_dir: Path | None = None,
    status: dict[str, Any] | None = None,
    events: list[dict[str, Any]] | None = None,
    extra: dict[str, Any] | None = None,
    sandbox: dict[str, Any] | None = None,
) -> Path:
    """Build and atomically write a redacted diagnostic JSON bundle outside `workspace`."""
    ws_real = Path(os.path.realpath(workspace))
    dest_abs = Path(os.path.abspath(out_path))
    if dest_abs == ws_real or ws_real in dest_abs.parents:
        raise ValueError("diagnostics.bundle запрещён внутри рабочей папки (workspace)")
    if dest_abs.resolve() != dest_abs:
        raise ValueError("diagnostics.bundle не пишет через симлинк")

    recent_events: list[dict[str, Any]] = []
    if events:
        recent_events = [_sanitize_value(e) for e in events[-200:]]
    elif session_dir is not None and (Path(session_dir) / "session.jsonl").is_file():
        lines = (Path(session_dir) / "session.jsonl").read_text(encoding="utf-8", errors="replace").splitlines()[-200:]
        for line in lines:
            try:
                recent_events.append(_sanitize_value(json.loads(line)))
            except ValueError:
                continue

    bundle: dict[str, Any] = {
        "schema_version": 1,
        "status": _sanitize_value(status or {}),
        "events": recent_events,
        "extra": _sanitize_value(extra or {}),
    }
    if sandbox is not None:
        bundle["sandbox"] = _sanitize_value(sandbox)
    dest_abs.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(dest_abs, json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", mode=0o600, create_parents=True)
    return dest_abs


def build_sandbox_verification_report(
    workdir: Path,
    *,
    outside_dir: Path | None = None,
    backend: str = "probe",
    write_probe: Callable[[Path], bool] | None = None,
    command_runner: Callable[[Sequence[str]], Any] | None = None,
    namespace_probe: Callable[[], NamespaceStatus] | None = None,
    require_pid_ns: bool = False,
    require_net_ns: bool = False,
    require_full_isolation: bool = False,
    fail_closed: bool = False,
) -> dict[str, Any]:
    """Run sandbox boundary self-verification for `sandbox --verify` / `doctor --verify-sandbox` (`H08-S01-03`)."""
    report = verify_sandbox_boundaries(
        workdir,
        outside_dir=outside_dir,
        backend=backend,
        write_probe=write_probe,
        command_runner=command_runner,
        namespace_probe=namespace_probe,
        require_pid_ns=require_pid_ns,
        require_net_ns=require_net_ns,
        require_full_isolation=require_full_isolation,
        fail_closed=fail_closed,
    )
    profile = classify_sandbox_completeness(report, backend=backend)
    payload = report.as_dict()
    payload["profile"] = profile.as_dict()
    payload["session_event"] = sandbox_enforcement_event(
        report,
        require_full_isolation=require_full_isolation,
        phase="verify",
    )
    return payload


def build_doctor_sandbox_section(
    workdir: Path,
    *,
    verify_sandbox: bool = False,
    outside_dir: Path | None = None,
    backend: str = "none",
    fs_isolated: bool = False,
    pid_isolated: bool = False,
    net_isolated: bool = False,
    require_full_isolation: bool = False,
    fail_closed: bool = False,
    write_probe: Callable[[Path], bool] | None = None,
    command_runner: Callable[[Sequence[str]], Any] | None = None,
    namespace_probe: Callable[[], NamespaceStatus] | None = None,
) -> dict[str, Any]:
    """Build the sandbox diagnostics section for `sqwidix doctor` / `doctor --verify-sandbox` (`H08-S01-03`, `H08-S03-05`)."""
    if verify_sandbox:
        verification = build_sandbox_verification_report(
            workdir,
            outside_dir=outside_dir,
            backend=backend,
            write_probe=write_probe,
            command_runner=command_runner,
            namespace_probe=namespace_probe,
            require_full_isolation=require_full_isolation,
            fail_closed=fail_closed,
        )
        profile_dict = verification["profile"]
        return {
            "verified": True,
            "ok": verification["ok"],
            "backend": profile_dict["backend"],
            "enforcement_completeness": profile_dict["enforcement_completeness"],
            "gaps": profile_dict["gaps"],
            "require_full_isolation": bool(require_full_isolation),
            "verification": verification,
        }

    profile = classify_sandbox_completeness(
        backend=backend,
        fs_isolated=fs_isolated,
        pid_isolated=pid_isolated,
        net_isolated=net_isolated,
    )
    if require_full_isolation and fail_closed:
        enforce_isolation_level(profile, require_full_isolation=True)
    return {
        "verified": False,
        "ok": (profile.completeness == SANDBOX_COMPLETENESS_FULL) if require_full_isolation else True,
        "backend": profile.backend,
        "enforcement_completeness": profile.completeness,
        "gaps": list(profile.gaps),
        "require_full_isolation": bool(require_full_isolation),
        "session_event": sandbox_enforcement_event(
            profile,
            require_full_isolation=require_full_isolation,
            phase="doctor",
        ),
    }


def build_execution_policy_sandbox_report(
    status: SandboxBackendProfile | SandboxBoundaryReport,
    *,
    require_full_isolation: bool = False,
    fail_closed: bool = False,
) -> dict[str, Any]:
    """Surface sandbox enforcement completeness in `execution-policy` reports (`H08-S03-05`)."""
    profile = status if isinstance(status, SandboxBackendProfile) else classify_sandbox_completeness(status)
    if require_full_isolation and fail_closed:
        enforce_isolation_level(profile, require_full_isolation=True)
    strict_ok = profile.completeness == SANDBOX_COMPLETENESS_FULL
    return {
        "backend": profile.backend,
        "enforcement_completeness": profile.completeness,
        "isolated_dimensions": {
            "filesystem": profile.fs_isolated,
            "pid_namespace": profile.pid_isolated,
            "net_namespace": profile.net_isolated,
        },
        "gaps": list(profile.gaps),
        "require_full_isolation": bool(require_full_isolation),
        "strict_ok": strict_ok,
        "session_event": sandbox_enforcement_event(
            status,
            require_full_isolation=require_full_isolation,
            phase="execution_policy",
        ),
    }


@dataclass(frozen=True)
class EndpointReachabilityReport:
    """Zero-cost provider endpoint reachability check for `sqwidix doctor` (`H08-S09-05`)."""

    base_url: str
    host: str
    port: int
    scheme: str
    dns_ok: bool
    tcp_ok: bool
    http_ok: bool
    http_status: int | None = None
    probe_method: str = "none"
    zero_cost: bool = True
    latency_ms: float = 0.0
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.dns_ok and self.tcp_ok and self.http_ok

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "base_url": self.base_url,
            "host": self.host,
            "port": self.port,
            "scheme": self.scheme,
            "dns_ok": self.dns_ok,
            "tcp_ok": self.tcp_ok,
            "http_ok": self.http_ok,
            "http_status": self.http_status,
            "probe_method": self.probe_method,
            "zero_cost": self.zero_cost,
            "latency_ms": round(self.latency_ms, 2),
            "detail": redact(self.detail),
        }


def _http_zero_cost_probe(url: str, *, method: str, timeout: float) -> tuple[bool, int | None, str]:
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
            return None

    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            return 200 <= status < 400, status, f"{method} {status}"
    except urllib.error.HTTPError as exc:
        status = exc.code
        exc.close()
        if status in (401, 403):
            return True, status, f"{method} {status} (reachable, auth required)"
        return False, status, f"{method} HTTP {status}"
    except (HTTPException, urllib.error.URLError, OSError, TimeoutError) as exc:
        return False, None, f"{method} {type(exc).__name__}"


def check_endpoint_reachability(
    base_url: str,
    *,
    timeout: float = 5.0,
    probe_models: bool = True,
    dns_resolver: Callable[[str, int], Any] | None = None,
    tcp_connector: Callable[[tuple[str, int], float], Any] | None = None,
    http_prober: Callable[[str, str, float], tuple[bool, int | None, str]] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> EndpointReachabilityReport:
    """Verify provider endpoint reachability with zero billable calls (`H08-S09-05`).

    Runs DNS resolution -> TCP connect -> HTTP HEAD (falling back to GET `/models` on
    HTTP 405/501). Never calls `/chat/completions` or any billable generation endpoint.
    """
    started = clock()
    parsed = urlsplit(base_url) if isinstance(base_url, str) else None
    if (
        parsed is None
        or parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return EndpointReachabilityReport(
            base_url=str(base_url),
            host="",
            port=0,
            scheme="",
            dns_ok=False,
            tcp_ok=False,
            http_ok=False,
            detail="invalid HTTP(S) base_url",
            latency_ms=(clock() - started) * 1000.0,
        )

    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)

    # 1. DNS check
    try:
        if dns_resolver is not None:
            dns_resolver(host, port)
        else:
            socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        return EndpointReachabilityReport(
            base_url=base_url,
            host=host,
            port=port,
            scheme=parsed.scheme,
            dns_ok=False,
            tcp_ok=False,
            http_ok=False,
            detail=f"dns_error: {type(exc).__name__}",
            latency_ms=(clock() - started) * 1000.0,
        )

    # 2. TCP connect check
    try:
        if tcp_connector is not None:
            conn = tcp_connector((host, port), timeout)
            if conn is not None and hasattr(conn, "close"):
                conn.close()
        else:
            with socket.create_connection((host, port), timeout=timeout):
                pass
    except OSError as exc:
        return EndpointReachabilityReport(
            base_url=base_url,
            host=host,
            port=port,
            scheme=parsed.scheme,
            dns_ok=True,
            tcp_ok=False,
            http_ok=False,
            detail=f"tcp_error: {type(exc).__name__}",
            latency_ms=(clock() - started) * 1000.0,
        )

    # 3. Zero-cost HTTP HEAD or GET /models probe (never /chat/completions)
    target_url = base_url.rstrip("/") + ("/models" if probe_models else "/")
    probe = http_prober or (lambda u, m, t: _http_zero_cost_probe(u, method=m, timeout=t))
    method = "HEAD"
    http_ok, status, detail = probe(target_url, method, timeout)
    if not http_ok and status in (405, 501) and probe_models:
        method = "GET /models"
        http_ok, status, detail = probe(target_url, "GET", timeout)

    return EndpointReachabilityReport(
        base_url=base_url,
        host=host,
        port=port,
        scheme=parsed.scheme,
        dns_ok=True,
        tcp_ok=True,
        http_ok=http_ok,
        http_status=status,
        probe_method=method,
        zero_cost=True,
        latency_ms=(clock() - started) * 1000.0,
        detail=detail,
    )


def build_doctor_endpoints_section(
    urls: Sequence[str] | Mapping[str, str],
    *,
    timeout: float = 5.0,
    probe_models: bool = True,
    dns_resolver: Callable[[str, int], Any] | None = None,
    tcp_connector: Callable[[tuple[str, int], float], Any] | None = None,
    http_prober: Callable[[str, str, float], tuple[bool, int | None, str]] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Build the zero-cost endpoint reachability section for `sqwidix doctor` (`H08-S09-05`)."""
    named: list[tuple[str, str]]
    if isinstance(urls, Mapping):
        named = [(str(k), str(v)) for k, v in urls.items()]
    else:
        named = [(f"endpoint_{idx}", str(u)) for idx, u in enumerate(urls)]
    reports: dict[str, dict[str, Any]] = {}
    all_ok = True
    for name, url in named:
        rep = check_endpoint_reachability(
            url,
            timeout=timeout,
            probe_models=probe_models,
            dns_resolver=dns_resolver,
            tcp_connector=tcp_connector,
            http_prober=http_prober,
            clock=clock,
        )
        reports[name] = rep.as_dict()
        all_ok = all_ok and rep.ok
    return {
        "ok": all_ok,
        "zero_cost": True,
        "endpoints": reports,
    }
