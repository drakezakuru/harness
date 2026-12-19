"""0.1.4.6 I1: Python reference validator follows contract 4 exactly like the TS IPC boundary (shared case table)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from sqwidix.desktop_contract import (
    MODEL_ID_RE,
    DesktopContractError,
    load_rules,
    permission_for_launch,
    validate_rpc_request,
)

ROOT = Path(__file__).resolve().parents[2]
CASES = json.loads((ROOT / "harness-app" / "tests" / "fixtures" / "contract4-launch-cases.json").read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_contract4_case(case):
    if case["expect"] == "ok":
        assert validate_rpc_request(case["request"])["op"] == case["request"]["op"]
        return
    with pytest.raises(DesktopContractError) as exc:
        validate_rpc_request(case["request"])
    assert exc.value.code == case["expect"]


def test_model_regex_matches_ts():
    src = (ROOT / "harness-app" / "src" / "shared" / "cycle-launch.ts").read_text(encoding="utf-8")
    m = re.search(r"export const MODEL_ID_RE = /(.+)/;", src)
    assert m and m.group(1) == MODEL_ID_RE.pattern


def test_rules_enums_and_token_ban():
    rules = load_rules()
    assert rules["enums"]["approval"] == ["careful", "smart", "ultra", "always"]
    assert "never" not in rules["enums"]["approval"]
    assert rules["enums"]["phase"] == ["plan", "build"]
    assert {"max_tokens", "maxTokens", "tokens", "goal", "role", "preset", "permission"} <= set(rules["forbiddenCycleStartFields"])


def test_permission_for_launch_matches_ts():
    # Owner decision 2026-12-19: approve → implementation. The phase does not lower the permission: a plan
    # launch needs `plan.approve`, which the protocol refuses in read_only; the sidecar keeps the plan run
    # itself read-only until approval.
    for phase in ("plan", "build"):
        for mode in ("careful", "smart", "always"):
            assert permission_for_launch(mode, phase) == "ask"
        assert permission_for_launch("ultra", phase) == "full"
