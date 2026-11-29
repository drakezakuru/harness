# SPDX-License-Identifier: AGPL-3.0-or-later
from datetime import UTC, datetime
from pathlib import Path

import pytest

from swarmdeck.services import roy_wave_dashboard
from swarmdeck.services.roy_master import (
    COLLECTED,
    FAILED,
    INTEGRATED,
    PENDING,
    RUNNING,
    AgentSlot,
    Chain,
    Wave,
)
from swarmdeck.services.roy_master import (
    TestRecord as WaveTestRecord,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError

NOW = datetime(2026, 10, 19, 21, 0, tzinfo=UTC)


def wave(
    *,
    wave_id: str = "w1",
    name: str = "первая",
    seq: int = 1,
    status: str = RUNNING,
    agents: tuple[AgentSlot, ...] = (AgentSlot("a14-one"), AgentSlot("a14-two")),
    test: WaveTestRecord | None = None,
    failure_reason: str | None = None,
    updated_at: str = "2026-10-19T21:00:00+00:00",
) -> Wave:
    return Wave(
        wave_id=wave_id,
        name=name,
        seq=seq,
        status=status,
        agents=agents,
        created_at=updated_at,
        updated_at=updated_at,
        test=test,
        failure_reason=failure_reason,
    )


def report(root: Path, name: str) -> None:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "REPORT.md").write_text("# REPORT\n\n## Что сделано\n- готово\n", "utf-8")


def build(chain: Chain, root: Path, **kwargs):
    return roy_wave_dashboard.build_dashboard(chain, root=root, now=NOW, **kwargs)


def test_empty_chain_asks_for_first_wave(tmp_path: Path) -> None:
    data = build(Chain(), tmp_path)
    assert data["state"] == "empty"
    assert data["waves"] == []
    assert data["next_action"]["kind"] == "empty"


def test_running_wave_waits_for_missing_reports(tmp_path: Path) -> None:
    report(tmp_path, "a14-one")
    data = build(Chain(waves=(wave(),)), tmp_path)
    card = data["waves"][0]
    assert card["reports"] == {"ready": 1, "total": 2, "all_ready": False}
    assert card["next_action"]["kind"] == "wait_reports"
    assert card["steps"][1]["state"] == "active"
    assert card["steps"][2]["detail"] == "REPORT.md: 1 из 2"


def test_running_wave_with_all_reports_offers_collect(tmp_path: Path) -> None:
    report(tmp_path, "a14-one")
    report(tmp_path, "a14-two")
    data = build(Chain(waves=(wave(),)), tmp_path)
    card = data["waves"][0]
    assert card["next_action"]["kind"] == "collect"
    assert card["steps"][1]["state"] == "done"
    assert card["steps"][2]["state"] == "done"
    assert card["steps"][3]["state"] == "active"


def test_collected_wave_offers_tests(tmp_path: Path) -> None:
    report(tmp_path, "a14-one")
    report(tmp_path, "a14-two")
    data = build(Chain(waves=(wave(status=COLLECTED),)), tmp_path)
    card = data["waves"][0]
    assert card["next_action"]["kind"] == "test"
    assert card["steps"][3]["state"] == "done"
    assert card["steps"][4]["state"] == "active"
    assert card["merge"]["state"] == "pending"


def test_integrated_wave_is_done_and_unblocks_next(tmp_path: Path) -> None:
    green = WaveTestRecord("green", "run-1", 30, 0, 0, 0, "art-1", "2026-10-19T20:00:00+00:00")
    data = build(Chain(waves=(wave(status=INTEGRATED, test=green),)), tmp_path)
    card = data["waves"][0]
    assert data["state"] == "done"
    assert card["next_action"]["kind"] == "next_wave"
    assert all(step["state"] == "done" for step in card["steps"])
    assert card["merge"]["state"] == "done"
    assert data["totals"]["test_passed"] == 30


def test_red_tests_block_chain_and_show_failure(tmp_path: Path) -> None:
    red = WaveTestRecord("red", "run-2", 10, 2, 1, 1, None, "2026-10-19T20:00:00+00:00")
    data = build(
        Chain(waves=(wave(status=FAILED, test=red, failure_reason="прогон красный"),)),
        tmp_path,
    )
    card = data["waves"][0]
    assert data["state"] == "blocked"
    assert card["next_action"]["kind"] == "fix"
    assert card["steps"][4]["state"] == "failed"
    assert data["totals"]["test_failed"] == 2


def test_pending_wave_is_blocked_by_failed_previous(tmp_path: Path) -> None:
    first = wave(wave_id="w1", name="первая", seq=1, status=FAILED, failure_reason="сборка")
    second = wave(wave_id="w2", name="вторая", seq=2, status=PENDING)
    data = build(Chain(waves=(first, second)), tmp_path)
    card = data["waves"][1]
    assert card["dependencies"][0]["ready"] is False
    assert card["next_action"]["kind"] == "blocked"
    assert "первая" in card["next_action"]["detail"]


def test_cost_and_agent_meta_reach_wave_card(tmp_path: Path) -> None:
    report(tmp_path, "a14-one")
    costs = {
        "w1": {
            "totals": {"known_cost_usd": "0.5", "unknown_calls": 0, "cost_known": True, "calls": 3, "tokens_total": 900},
            "by_agent": [{"label": "a14-one", "known_cost_usd": "0.5", "calls": 3, "unknown_calls": 0}],
        }
    }
    meta = {"a14-one": {"task_id": "11111111-1111-1111-1111-111111111111", "status": "running"}}
    card = build(Chain(waves=(wave(),)), tmp_path, cost_by_wave=costs, agents_meta=meta)["waves"][0]
    assert card["cost"]["known_cost_usd"] == "0.5"
    assert card["cost"]["by_agent"][0]["agent"] == "a14-one"
    assert card["agents"][0]["task_id"] == "11111111-1111-1111-1111-111111111111"
    assert card["agents"][0]["cost_usd"] == "0.5"


def test_agent_card_reads_report_and_blocks_path_escape(tmp_path: Path) -> None:
    report(tmp_path, "a14-one")
    card = roy_wave_dashboard.agent_card(Chain(waves=(wave(agents=(AgentSlot("a14-one"),)),)), "a14-one", root=tmp_path)
    assert card["kind"] == "agent"
    assert card["report"]["available"] is True
    assert "Что сделано" in card["report"]["text"]
    with pytest.raises(SwarmError) as error:
        roy_wave_dashboard.agent_card(Chain(), "../etc", root=tmp_path)
    assert error.value.code == ErrorCode.not_found