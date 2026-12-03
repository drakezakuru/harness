"""Tests for `harness sidecar --json --config ...` CLI entrypoint (`SID-07`)."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from harness.cli import main as cli_main


def test_cli_sidecar_argv_rejects_detach_and_ssh_and_runs_json(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = tmp_path / "harness.toml"
    cfg.write_text(
        f'[workspace]\nroot = "{ws}"\n[session]\ndir = "{tmp_path / "sessions"}"\n',
        encoding="utf-8",
    )

    for bad_flag in ("--detach", "--key-file", "--known-hosts", "--host"):
        with pytest.raises(SystemExit) as info:
            cli_main(["sidecar", "--json", "--config", str(cfg), bad_flag, "x"])
        assert info.value.code == 2

    stdin = io.StringIO(json.dumps({"v": 1, "id": "q1", "cmd": "shutdown"}) + "\n")
    stdout = io.StringIO()
    stderr = io.StringIO()
    rc = cli_main(["sidecar", "--json", "--config", str(cfg)], stdin=stdin, stdout=stdout, stderr=stderr)
    assert rc == 0
    lines = [json.loads(ln) for ln in stdout.getvalue().splitlines() if ln.strip()]
    assert lines[0]["event"] == "ready"
    assert lines[1]["id"] == "q1" and lines[1]["ok"] is True
