"""Host-only redacted `diagnostics.bundle` writer (`LIF-08`).

Writes ONLY outside `workspace`, never logs or preserves raw secrets, CLI paths,
or host environment variables, and sets atomic `0o600` file permissions.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from harness.atomic_write import atomic_write_text
from harness.execution import (
    SANDBOX_COMPLETENESS_FULL,
    NamespaceStatus,
    SandboxBackendProfile,
    SandboxBoundaryReport,
    classify_sandbox_completeness,
    enforce_isolation_level,
    sandbox_enforcement_event,
    verify_sandbox_boundaries,
)
from harness.safety import redact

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
