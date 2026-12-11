"""Tests for `McpGate` and `McpServerConfig` (`EXT-03`, `D29`, `N5`)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest

from sqwidix.mcp import McpError, McpGate, McpServerConfig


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
    {"url": "https://mcp.example.invalid/"},
    {"headers": {"Fixture-Header": "synthetic-value"}},
    {"allowed_hosts": ["mcp.example.invalid"]},
])
def test_stdio_config_rejects_http_fields(overrides: dict) -> None:
    config = {"name": "docs", "transport": "stdio", "command": "local-docs", **overrides}
    with pytest.raises(McpError, match="does not accept"):
        McpServerConfig.from_dict(config)


def test_http_config_is_accepted_but_masks_header_values() -> None:
    cfg = McpServerConfig.from_dict({
        "name": "remote",
        "transport": "http",
        "url": "https://mcp.example.invalid/mcp",
        "headers": {"Fixture-Header": "synthetic-value"},
        "allowed_tools": ["lookup"],
    })
    pub = cfg.public_view()
    assert pub["header_keys"] == ["Fixture-Header"]
    assert "synthetic-value" not in str(pub)
    assert pub["allowed_hosts"] == ["mcp.example.invalid"]
    assert cfg.transport == "http"


def test_http_config_requires_an_endpoint() -> None:
    with pytest.raises(McpError, match="requires url"):
        McpServerConfig(name="remote", transport="http")


def test_gate_dispatches_http_config_to_its_executor() -> None:
    executor = Mock(return_value="ok")
    config = McpServerConfig(name="remote", transport="http", url="https://mcp.example.invalid/mcp",
                             allowed_tools=frozenset({"lookup"}))
    out = McpGate([config]).call_tool("remote", "lookup", executor)
    assert "ok" in out
    executor.assert_called_once_with(config, "lookup")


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
