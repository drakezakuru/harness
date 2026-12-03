"""Unified redaction tests (SAF-08, B4)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from harness import cli
from harness.actions import Action
from harness.loop import AgentLoop, _build
from harness.safety import redact
from harness.session import Session
from harness.tui.chat_repl import export_session_markdown
from conftest import FakeBridge, FakeModel, act, make_deps


@pytest.mark.parametrize("sample", [
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA\n-----END RSA PRIVATE KEY-----",
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
    "Authorization: Basic dXNlcjpzZWNyZXRwYXNz",
    "Cookie: sessionid=abcdef1234567890",
    "https://alice:supersecret123@example.com/repo.git",
    "HARNESS_OWNER_PASSWORD=my-owner-secret",
    "sk-abcdefghijklmnopqrstuvwxyz123456",
])
def test_redaction_strips_all_secret_classes(sample: str) -> None:
    cleaned = redact(sample)
    assert "MIIEpAIBAAKCAQEA" not in cleaned
    assert "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U" not in cleaned
    assert "dXNlcjpzZWNyZXRwYXNz" not in cleaned
    assert "abcdef1234567890" not in cleaned
    assert "supersecret123" not in cleaned
    assert "my-owner-secret" not in cleaned
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in cleaned
    assert "[секрет вырезан]" in cleaned


def test_export_session_markdown_redacts_and_denies_secret_output_path(tmp_path: Path) -> None:
    s = Session(tmp_path / "sessions", "s-exp").create()
    s.append_step({"agent": "root", "step": 1, "action": "read", "note": "Authorization: Basic dXNlcjpzZWNyZXQ="})
    md = export_session_markdown(tmp_path / "sessions", "s-exp")
    assert "dXNlcjpzZWNyZXQ=" not in md

    cfg_path = tmp_path / "harness.toml"
    cfg_path.write_text(f'[workspace]\nroot = "{tmp_path / "ws"}"\n[session]\ndir = "{tmp_path / "sessions"}"\n', encoding="utf-8")
    (tmp_path / "ws").mkdir()
    assert cli.main(["sessions", "export", "s-exp", "-o", str(tmp_path / ".env"), "--config", str(cfg_path)]) == 2
    assert not (tmp_path / ".env").exists()

    out_md = tmp_path / "report.md"
    assert cli.main(["sessions", "export", "s-exp", "-o", str(out_md), "--config", str(cfg_path)]) == 0
    assert (out_md.stat().st_mode & 0o777) == 0o600
    assert "dXNlcjpzZWNyZXQ=" not in out_md.read_text(encoding="utf-8")


def test_loop_brief_redacts_secrets(cfg) -> None:
    deps, _ = make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge())
    s = Session(Path(cfg.session.dir), "s-brief").create()
    loop = _build(cfg, deps, s, role="coder")
    brief = loop._brief(Action("web_fetch", {"url": "https://user:topsecret99@example.com/a"}))
    assert "topsecret99" not in brief
