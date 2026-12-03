"""Host-only redacted `diagnostics.bundle` writer (`LIF-08`).

Writes ONLY outside `workspace`, never logs or preserves raw secrets, CLI paths,
or host environment variables, and sets atomic `0o600` file permissions.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from harness.atomic_write import atomic_write_text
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

    bundle = {
        "schema_version": 1,
        "status": _sanitize_value(status or {}),
        "events": recent_events,
        "extra": _sanitize_value(extra or {}),
    }
    dest_abs.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(dest_abs, json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", mode=0o600, create_parents=True)
    return dest_abs
