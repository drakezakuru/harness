"""Unit tests for P1-1 agent loop security and action_judge secret category."""

from __future__ import annotations

from pathlib import Path

from swarmdeck.agents.actions import Bash, Code, Patch, ReadFile, WriteFile
from swarmdeck.agents.loop import _State, _check_path_policy
from swarmdeck.services.action_judge import dangerous_reasons
from swarmdeck.services.path_policy import redact_secrets


def test_loop_blocks_secret_paths_and_allows_example(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (ws / ".env.example").write_text("SECRET=example\n", encoding="utf-8")
    (ws / "id_rsa").write_text("KEY\n", encoding="utf-8")

    state = _State(messages=[])
    state.workspace = str(ws)

    assert _check_path_policy(ReadFile(path=".env"), state) is not None
    assert _check_path_policy(WriteFile(path=".env.local", content="x"), state) is not None
    assert _check_path_policy(ReadFile(path="id_rsa"), state) is not None
    assert _check_path_policy(Bash(command="cat /etc/passwd"), state) is not None
    assert _check_path_policy(Code(code="open('.env').read()"), state) is not None
    assert _check_path_policy(ReadFile(path=".env.example"), state) is None


def test_action_judge_detects_secret_category_for_files_and_shell():
    assert "secret" in dangerous_reasons(ReadFile(path=".env"))
    assert "secret" in dangerous_reasons(WriteFile(path="id_rsa", content="x"))
    assert "secret" in dangerous_reasons(Patch(path="server.key", hunks=()))
    assert "secret" in dangerous_reasons(Bash(command="cat ~/.ssh/id_rsa"))
    assert "secret" in dangerous_reasons(Code(code="open('.env').read()"))


def test_redact_secrets_masks_tokens():
    text = "token=sk-abcdefghijklmnop1234"
    assert "sk-abcdefghijklmnop1234" not in redact_secrets(text)
