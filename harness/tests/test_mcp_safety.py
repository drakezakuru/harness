"""Tests for `McpGate` and `McpServerConfig` (`EXT-03`, `D29`, `N5`)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest

from sqwidix.mcp import McpError, McpGate, McpServerConfig, clean_mcp_env
from sqwidix.network_gate import NetworkGate


def test_config_rejects_unknown_fields_and_masks_secrets() -> None:
    with pytest.raises(McpError, match="unknown_field"):
        McpServerConfig.from_dict({"name": "s", "transport": "stdio", "command": "echo", "bogus": 1})

    cfg = McpServerConfig.from_dict({
        "name": "docs",
        "transport": "stdio",
        "command": "local-docs",
        "env": {"FIXTURE": "synthetic-value"},
        "allowed_tools": ["search"],
    })
    pub = cfg.public_view()
    assert "synthetic-value" not in str(pub)
    assert pub["env_keys"] == ["FIXTURE"]


@pytest.mark.parametrize("overrides", [
    {"transport": "http", "url": "https://mcp.example.invalid/"},
    {"url": "https://mcp.example.invalid/"},
    {"headers": {"Fixture-Header": "synthetic-value"}},
])
def test_runnable_config_rejects_http_and_probe_fields(overrides: dict) -> None:
    config = {"name": "docs", "transport": "stdio", "command": "local-docs", **overrides}
    with pytest.raises(McpError, match="probe only"):
        McpServerConfig.from_dict(config)


def test_gate_rejects_http_even_if_parser_is_bypassed() -> None:
    executor = Mock()
    network_gate = NetworkGate(enabled=True)
    network_gate.authorize = Mock(return_value="93.184.216.34")
    config = McpServerConfig(name="remote", transport="stdio", command="local-docs", allowed_tools=frozenset({"lookup"}))
    object.__setattr__(config, "transport", "http")  # Simulate a non-stdio config bypassing construction validation.
    with pytest.raises(McpError, match="probe only"):
        McpGate([config], network_mode="gate", network_gate=network_gate).call_tool("remote", "lookup", executor)
    network_gate.authorize.assert_not_called()
    executor.assert_not_called()


def test_runnable_config_constructor_rejects_http() -> None:
    with pytest.raises(McpError, match="probe only"):
        McpServerConfig(name="remote", transport="http")


def test_mcp_denied_in_read_only_waiting_plan_and_subagents(tmp_path: Path) -> None:
    srv = McpServerConfig.from_dict({
        "name": "local",
        "transport": "stdio",
        "command": "tool",
        "allowed_tools": ["lookup"],
    })
    # D29: even with readOnlyHint=True, read_only & waiting_plan & read_only subagent block MCP
    for kwargs in (
        {"permission_mode": "read_only"},
        {"waiting_plan": True},
        {"is_read_only_subagent": True},
    ):
        gate = McpGate([srv], **kwargs)
        with pytest.raises(McpError, match="forbidden"):
            gate.call_tool("local", "lookup", lambda *_: "ok", read_only_hint=True)

    # Default-deny allowlist & redaction + artifact offload
    active_gate = McpGate([srv], permission_mode="ask", artifacts_dir=tmp_path / "arts")
    with pytest.raises(McpError, match="allowlist"):
        active_gate.call_tool("local", "unlisted", lambda *_: "no")

    out = active_gate.call_tool("local", "lookup", lambda *_: "sk-12345678901234567890 " + ("Z" * 20_000))
    assert "sk-1234" not in out and "artifact_id:" in out and "<untrusted_content" in out



def test_clean_mcp_env_keeps_explicit_values_without_parent_credentials() -> None:
    env = clean_mcp_env({"CUSTOM": "1"})
    assert env["CUSTOM"] == "1" and "AWS_SECRET_ACCESS_KEY" not in env
