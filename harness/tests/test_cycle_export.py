"""Tests for `export_cycle` (`LIF-08` / `D4`)."""

from __future__ import annotations

from pathlib import Path

import pytest

from harness.cycle_export import export_cycle


def test_cycle_export_redacts_excludes_secrets_escapes_xss_and_writes_outside_ws(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()

    with pytest.raises(ValueError, match="workspace"):
        export_cycle(ws / "report.md", workspace=ws, summary="ok")

    out = tmp_path / "export.md"
    md = export_cycle(
        out,
        workspace=ws,
        summary="Summary <script>alert(1)</script> sk-12345678901234567890",
        files=[".env", "src/app.py", ".git/config"],
        findings=[{"id": "f1", "severity": "high", "location": "src/app.py:1", "summary": "[click](javascript:alert(1))"}],
        evidence=[{"check_id": "pytest", "status": "pass", "exit_code": 0, "error_code": "ok", "artifact_id": "v-1.log"}],
        not_checked=["e2e"],
    )
    assert (out.stat().st_mode & 0o777) == 0o600
    assert ".env" not in md and ".git/config" not in md
    assert "src/app.py" in md
    assert "<script>" not in md and "javascript:" not in md and "sk-1234" not in md
