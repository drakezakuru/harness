"""Non-destructive readiness probes: DELIVERY-5 of the verified spec."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any, Mapping
from contextlib import closing

DISK_DEGRADED_PERCENT = 90.0
CONNECTED_STATES = {"connected", "running", "ok"}


def _check(status: str, detail: str | None = None, **extra: Any) -> dict[str, Any]:
    return {"status": status, **({"detail": detail} if detail else {}), **extra}


def _probe_state_db(path: Path) -> dict[str, Any]:
    if not path.exists():
        return _check("ok", "not initialized")
    try:
        with closing(sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=1.0)) as conn:
            conn.execute("PRAGMA query_only = ON")
            conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
        return _check("ok")
    except Exception as exc:
        return _check("degraded", type(exc).__name__)


def _probe_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return _check("ok", "using defaults")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return _check("degraded", f"invalid config ({type(exc).__name__})")
    return _check("ok") if raw is None or isinstance(raw, dict) else _check("degraded", "top level is not a mapping")


def _probe_disk(home: Path) -> dict[str, Any]:
    try:
        usage = shutil.disk_usage(home)
    except Exception as exc:
        return _check("degraded", type(exc).__name__)
    used_pct = round((usage.used / usage.total) * 100, 1) if usage.total else 0.0
    return _check(
        "degraded" if used_pct >= DISK_DEGRADED_PERCENT else "ok",
        used_percent=used_pct,
        free_bytes=usage.free,
    )


def _probe_gateway(runtime_status: Mapping[str, Any]) -> dict[str, Any]:
    state = str(runtime_status.get("gateway_state") or "unknown")
    platforms = runtime_status.get("platforms")
    platforms = platforms if isinstance(platforms, dict) else {}
    connected = sum(
        isinstance(value, Mapping) and str(value.get("state") or value.get("status") or "").lower() in CONNECTED_STATES
        for value in platforms.values()
    )
    return _check(
        "ok" if state in {"running", "draining"} else "degraded",
        state=state,
        connected_platforms=connected,
        platforms=len(platforms),
    )


def collect_readiness(
    *,
    home: Path,
    configured_model: str,
    runtime_status: Mapping[str, Any] | None = None,
    active_api_runs: int = 0,
    process_completion_queue_depth: int = 0,
    active_delegations: int = 0,
) -> dict[str, Any]:
    """Status and counts only: no config values, credentials, paths or payloads."""
    home = Path(home)
    runtime = runtime_status if isinstance(runtime_status, Mapping) else {}
    state_db = _probe_state_db(home / "state.db")
    store = runtime.get("session_store")
    store_status = str(store.get("status") or "unknown") if isinstance(store, Mapping) else "unknown"
    if store_status in {"ok", "unavailable", "retrying"}:
        session_store = _check(store_status)
    elif state_db.get("detail") == "corrupt":
        session_store = _check("unavailable", "corrupt")
    else:
        session_store = _check("ok" if state_db.get("status") == "ok" else "unavailable")
    checks = {
        "state_db": state_db,
        "session_store": session_store,
        "config": _probe_config(home / "config.json"),
        "model": _check("ok" if str(configured_model or "").strip() else "degraded"),
        "disk": _probe_disk(home),
        "gateway": _probe_gateway(runtime),
        "background_queues": _check(
            "ok",
            active_api_runs=max(0, int(active_api_runs)),
            process_completions=max(0, int(process_completion_queue_depth)),
            active_delegations=max(0, int(active_delegations)),
        ),
    }
    return {
        "status": "ok" if all(check.get("status") == "ok" for check in checks.values()) else "degraded",
        "checks": checks,
    }
