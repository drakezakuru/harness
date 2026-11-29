"""Exercise public terminal entrypoints without credentials or a running panel."""

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from harness import cli


@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_surface_contract_does_not_load_configuration(monkeypatch, flags):
    def unexpected_config(*args, **kwargs):
        pytest.fail("surface discovery must not load configuration")

    monkeypatch.setattr(cli, "load", unexpected_config)
    out, err = io.StringIO(), io.StringIO()
    assert cli.main(["surfaces", *flags], stdout=out, stderr=err) == 0
    assert err.getvalue() == ""
    if flags:
        manifest = json.loads(out.getvalue())
        assert manifest["default_entrypoint"] == "harness chat"
    else:
        assert "harness chat" in out.getvalue()


def test_real_terminal_chat_help_and_exit(tmp_path):
    config = tmp_path / "local.toml"
    config.write_text("[model]\nmodel = 'local-check'\nbase_url = 'http://127.0.0.1:1/v1'\n", encoding="utf-8")
    # No model request is needed to start the REPL or use these local slash commands.
    result = subprocess.run(
        [sys.executable, "-m", "harness.cli", "chat", "--offline", "--config", str(config)],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(Path(cli.__file__).resolve().parents[1]), "HOME": str(tmp_path)},
        input="/help\n/status\n/exit\n", encoding="utf-8", capture_output=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert "offline-режим (явно)" in result.stderr
    for text in ("harness chat (model=local-check", "/steer", "/resume", "выход."):
        assert text in result.stdout
