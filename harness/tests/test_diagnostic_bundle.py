"""Tests for `build_diagnostic_bundle` (`LIF-08` / `diagnostics.bundle`)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness.diagnostics import build_diagnostic_bundle


def test_diagnostic_bundle_redacted_0600_and_outside_workspace(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    out = tmp_path / "diag.json"

    with pytest.raises(ValueError, match="workspace"):
        build_diagnostic_bundle(ws / "leak.json", workspace=ws)

    link = tmp_path / "sym.json"
    link.symlink_to(tmp_path / "real.json")
    with pytest.raises(ValueError, match="симлинк"):
        build_diagnostic_bundle(link, workspace=ws)

    written = build_diagnostic_bundle(
        out,
        workspace=ws,
        status={"state": "error", "cli_path": "/secret/bin/harness", "note": "key sk-12345678901234567890"},
        events=[{"event": "error", "message": "Authorization: Bearer my-secret-jwt-token-xyz", "env": {"HOME": "/u"}}],
    )
    assert (written.stat().st_mode & 0o777) == 0o600
    text = written.read_text(encoding="utf-8")
    assert "sk-1234" not in text and "my-secret-jwt" not in text and "/secret/bin/harness" not in text
    parsed = json.loads(text)
    assert parsed["status"]["cli_path"] == "<redacted>"
    assert parsed["events"][0]["env"] == "<redacted>"
