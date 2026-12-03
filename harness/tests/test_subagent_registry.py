"""Tests for `SubagentRegistry` (`ROL-01`, `ROL-02`, `T23`) and `self_dev.py:51`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness.safety import READ_ONLY_TOOLS
from harness.self_dev import DEFAULT_ROLES_DIR
from harness.subagent_registry import (
    RoleNotFoundError,
    RoleValidationError,
    SubagentRegistry,
    resolve_model,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
LOCAL_ROLES_DIR = REPO_ROOT / "roles" / "local"


def test_loads_all_12_clean_room_mit_roles_and_manifest() -> None:
    manifest = json.loads((LOCAL_ROLES_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["license"] == "MIT"
    expected_roles = {
        "critic-general",
        "critic-adversarial",
        "reviewer",
        "security-auditor",
        "qa-engineer",
        "idea-architect",
        "client-first-run",
        "client-impatient",
        "client-accessibility",
        "client-maintainer",
        "implementer",
        "lead",
        "arbiter",
    }
    assert {e["name"] for e in manifest["roles"]} == expected_roles

    reg = SubagentRegistry.load(LOCAL_ROLES_DIR)
    for role in expected_roles:
        spec = reg.get(role)
        assert spec.license == "MIT"
        assert spec.can_ask_user is False
        if role == "arbiter":
            assert spec.read_only is True
            assert spec.spawnable is False
            assert spec.output == "findings"
            assert spec.tools <= (READ_ONLY_TOOLS | {"jev_ask", "finish"})
        elif role not in ("implementer", "lead"):
            assert spec.read_only is True
            assert spec.spawnable is True
            assert spec.output == "findings"
            assert spec.tools <= (READ_ONLY_TOOLS | {"jev_ask", "finish"})
        else:
            assert spec.spawnable is False


def test_unknown_role_raises_without_fallback_to_quarantined_dirs() -> None:
    reg = SubagentRegistry.load(LOCAL_ROLES_DIR)
    # Quarantined deploy/verification or rooms/self-dev roles must NOT be reachable
    for forbidden in ("does-not-exist", "self-dev-loop", "client-ux", "deploy-verifier"):
        with pytest.raises(RoleNotFoundError):
            reg.get(forbidden)
    assert DEFAULT_ROLES_DIR.name == "self-dev"
    assert DEFAULT_ROLES_DIR.parent.name == "rooms"


def test_save_custom_role_validates_and_writes_atomically(tmp_path: Path) -> None:
    reg = SubagentRegistry.load(LOCAL_ROLES_DIR)
    custom_dir = tmp_path / "roles_custom"
    spec = reg.save_custom(
        {
            "name": "perf-critic",
            "title": "Perf Critic",
            "description": "Finds O(N^2) hot paths sk-12345678901234567890",
            "prompt": "Check complexity only.",
            "read_only": True,
            "max_turns": 8,
            "tags": ["perf"],
        },
        target_dir=custom_dir,
    )
    assert spec.read_only is True and spec.can_ask_user is False
    assert "sk-1234" not in spec.description
    reloaded = SubagentRegistry.load(custom_dir, include_builtins=False)
    assert reloaded.get("perf-critic").max_turns == 8

    with pytest.raises(RoleValidationError):
        reg.save_custom({"name": "../bad", "prompt": "x"}, target_dir=custom_dir)
    with pytest.raises(RoleValidationError):
        reg.save_custom({"name": "coder", "prompt": "override attempt"}, target_dir=custom_dir)


def test_model_precedence_order() -> None:
    assert resolve_model(per_invocation="m-inv", role_model="m-role", project_model="m-proj", main_model="m-main") == "m-inv"
    assert resolve_model(role_model="m-role", project_model="m-proj", main_model="m-main") == "m-role"
    assert resolve_model(project_model="m-proj", main_model="m-main") == "m-proj"
    assert resolve_model(main_model="m-main") == "m-main"
