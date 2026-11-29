"""Unit tests for P1-1 path_policy."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from dontdo.guards.base import GuardViolation
from swarmdeck.services import path_policy as pp


def test_denies_secrets_and_allows_example_and_pub(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    for name in (".env", ".env.local", "id_rsa", "secret.key", "cert.pem", ".env.example", "deploy.pub"):
        (ws / name).write_text("data\n", encoding="utf-8")

    for denied in (".env", ".env.local", "id_rsa", "secret.key", "cert.pem"):
        with pytest.raises(GuardViolation):
            pp.check_path(ws, denied, action_kind="read", require_regular_file=True)

    assert pp.check_path(ws, ".env.example", action_kind="read", require_regular_file=True) == (ws / ".env.example").resolve()
    assert pp.check_path(ws, "deploy.pub", action_kind="read", require_regular_file=True) == (ws / "deploy.pub").resolve()


def test_denies_symlink_escape_and_broken_symlink(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")

    (ws / "escape_link").symlink_to(outside)
    (ws / "broken_link").symlink_to(ws / "does_not_exist")

    with pytest.raises(GuardViolation):
        pp.check_path(ws, "escape_link", action_kind="read")
    with pytest.raises(GuardViolation):
        pp.check_path(ws, "broken_link", action_kind="read")


def test_denies_write_to_protected_repo_files(tmp_path: Path):
    ws = tmp_path / "ws"
    (ws / "dontdo").mkdir(parents=True)
    (ws / "AGENTS.md").write_text("# agents\n", encoding="utf-8")
    (ws / "dontdo" / "rules.md").write_text("# rules\n", encoding="utf-8")

    # Read is allowed, write is denied
    assert pp.check_path(ws, "AGENTS.md", action_kind="read") == (ws / "AGENTS.md").resolve()
    with pytest.raises(GuardViolation):
        pp.check_path(ws, "AGENTS.md", action_kind="write")
    with pytest.raises(GuardViolation):
        pp.check_path(ws, "dontdo/rules.md", action_kind="write")


def test_owner_allowlist_single_use_and_ttl(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    env_file = ws / ".env"
    env_file.write_text("KEY=1\n", encoding="utf-8")
    resolved = env_file.resolve()

    now = datetime.now(UTC)
    allowance = pp.PathAllowance(
        session_id="sess-1",
        action_kind="read",
        path_hash=pp.path_hash(resolved),
        expires_at=now + timedelta(minutes=15),
        decided_by="owner-1",
    )
    allowances = [allowance]

    # First use succeeds
    assert pp.check_path(ws, ".env", action_kind="read", allowances=allowances, session_id="sess-1", now=now) == resolved
    # Second use fails (single-use consumed)
    with pytest.raises(GuardViolation):
        pp.check_path(ws, ".env", action_kind="read", allowances=allowances, session_id="sess-1", now=now)

    # Expired allowance fails
    expired = pp.PathAllowance(
        session_id="sess-1",
        action_kind="read",
        path_hash=pp.path_hash(resolved),
        expires_at=now - timedelta(seconds=1),
        decided_by="owner-1",
    )
    with pytest.raises(GuardViolation):
        pp.check_path(ws, ".env", action_kind="read", allowances=[expired], session_id="sess-1", now=now)
