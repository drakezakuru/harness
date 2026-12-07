from __future__ import annotations

import pytest

from sqwidix.arbiter import ArbiterEscalator
from sqwidix.safety import READ_ONLY_TOOLS
from sqwidix.subagent_registry import default_registry


def test_arbiter_role_read_only_foreground_and_triggers_on_two_disagreements() -> None:
    spec = default_registry().get("arbiter")
    assert spec.read_only is True
    assert spec.spawnable is False

    esc = ArbiterEscalator(threshold=2)
    assert esc.record_disagreement("null-check", "already guarded upstream", "missing guard in callee") == 1
    assert esc.should_escalate() is False
    with pytest.raises(RuntimeError, match="at least 2"):
        esc.resolve()

    assert esc.record_disagreement("lock-order", "safe order", "ABBA deadlock risk") == 2
    assert esc.should_escalate() is True

    verdict = esc.resolve(
        judge_fn=lambda recs, sp, allowed: {
            "winning_position": "reviewer" if allowed == READ_ONLY_TOOLS else "implementer",
            "resolution": f"Reviewed {len(recs)} disagreements cleanly",
            "required_action": "Add canonical lock ordering",
        }
    )
    assert verdict.escalated is True
    assert verdict.winning_position == "reviewer"
    assert verdict.role_read_only is True
    assert verdict.role_spawnable is False
    assert esc.count == 0
