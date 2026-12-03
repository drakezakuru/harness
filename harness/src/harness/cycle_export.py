"""Safe `cycle.export` formatter and writer (`LIF-08` / `D4`).

Writes ONLY outside `workspace` (never mutates workspace), excludes secret paths,
applies `redact()`, and escapes HTML/Markdown XSS vectors.
"""

from __future__ import annotations

import html
import json
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from harness.atomic_write import atomic_write_text
from harness.safety import redact
from harness.secret_paths import is_secret_path, is_secret_read_denied

_JS_URL_RE = re.compile(r"javascript:", re.IGNORECASE)


def _escape_md_html(text: str) -> str:
    red = redact(str(text))
    red = _JS_URL_RE.sub("blocked-scheme:", red)
    return html.escape(red, quote=True)


def _filter_files(files: Sequence[str]) -> list[str]:
    safe: list[str] = []
    for f in files:
        s = str(f)
        if is_secret_path(s) or is_secret_read_denied(s):
            continue
        safe.append(_escape_md_html(s))
    return safe


def export_cycle(
    out_path: Path | None,
    *,
    workspace: Path,
    summary: str,
    findings: Sequence[dict[str, Any]] = (),
    files: Sequence[str] = (),
    evidence: Sequence[dict[str, Any]] = (),
    not_checked: Sequence[str] = (),
    fmt: str = "markdown",
) -> str:
    """Format cycle report safely (`markdown` or `json`) and write atomically outside `workspace`."""
    if fmt not in ("markdown", "json"):
        raise ValueError(f"unsupported export format: {fmt!r}")
    safe_files = _filter_files(files)
    safe_not_checked = [_escape_md_html(str(x)) for x in not_checked]
    safe_findings = [
        {
            "id": _escape_md_html(str(f.get("id", ""))),
            "severity": _escape_md_html(str(f.get("severity", ""))),
            "location": _escape_md_html(str(f.get("location", ""))),
            "summary": _escape_md_html(str(f.get("summary", f.get("why", "")))),
        }
        for f in findings
    ]
    safe_evidence = [
        {
            "check_id": _escape_md_html(str(ev.get("check_id", ""))),
            "status": _escape_md_html(str(ev.get("status", ""))),
            "exit_code": ev.get("exit_code"),
            "error_code": _escape_md_html(str(ev.get("error_code", ""))),
            "artifact_id": _escape_md_html(str(ev.get("artifact_id", ""))),
        }
        for ev in evidence
    ]

    if fmt == "json":
        content = json.dumps(
            {
                "version": 1,
                "summary": _escape_md_html(summary),
                "files": safe_files,
                "findings": safe_findings,
                "evidence": safe_evidence,
                "not_checked": safe_not_checked,
            },
            ensure_ascii=False,
            indent=2,
        ) + "\n"
    else:
        lines = [
            "# Cycle Report",
            "",
            "## Summary",
            _escape_md_html(summary),
            "",
            "## Files",
            *([f"- `{p}`" for p in safe_files] or ["- (none)"]),
            "",
            "## Findings",
            *([f"- **[{f['severity']}]** `{f['location']}`: {f['summary']}" for f in safe_findings] or ["- (none)"]),
            "",
            "## Evidence",
            *([f"- `{e['check_id']}`: {e['status']} (code={e['exit_code']}, artifact={e['artifact_id']})" for e in safe_evidence] or ["- (none)"]),
            "",
            "## Not Checked",
            *([f"- {item}" for item in safe_not_checked] or ["- (none)"]),
            "",
        ]
        content = "\n".join(lines)

    if out_path is not None:
        ws_real = Path(os.path.realpath(workspace))
        dest_abs = Path(os.path.abspath(out_path))
        if dest_abs == ws_real or ws_real in dest_abs.parents:
            raise ValueError("cycle.export запрещён внутри рабочей папки (workspace)")
        if dest_abs.resolve() != dest_abs:
            raise ValueError("cycle.export не пишет через симлинк")
        dest_abs.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(dest_abs, content, mode=0o600, create_parents=True)

    return content
