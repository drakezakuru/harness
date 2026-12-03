"""Tests for deterministic `role_router` (`ROL-07`)."""

from __future__ import annotations

from harness.role_router import ROUTER_CANDIDATES, route_roles


def test_router_is_deterministic_capped_at_4_and_redacts_secrets() -> None:
    d1 = route_roles(
        "Audit auth token path traversal and regression tests for narrow keyboard UI with sk-12345678901234567890",
        files=["src/auth.ts", "tests/test_a11y.tsx"],
    )
    d2 = route_roles(
        "Audit auth token path traversal and regression tests for narrow keyboard UI with sk-12345678901234567890",
        files=["src/auth.ts", "tests/test_a11y.tsx"],
    )
    assert d1 == d2
    assert 1 <= len(d1.roles) <= 4
    assert all(r in ROUTER_CANDIDATES for r in d1.roles)
    assert "security-auditor" in d1.roles
    assert "qa-engineer" in d1.roles
    assert "sk-1234" not in d1.brief
