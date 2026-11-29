from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from swarmdeck.services import roy_control
from swarmdeck.wire.errors import ErrorCode, SwarmError


def node(**overrides):
    base = {
        "node_id": str(uuid.uuid4()),
        "name": "chi1",
        "host": "127.0.0.1",
        "roles": ["swarmdeck"],
        "max_agents": 2,
        "enabled": True,
        "online": True,
        "queue_depth": 0,
        "metrics": {
            "load1": 0.5,
            "load5": 0.4,
            "ram_free_mb": 4096,
            "ram_total_mb": 8192,
            "disk_free_gb": 100.0,
            "agents_running": 0,
            "agents_max": 2,
            "measured_at": None,
        },
        "source": "database",
    }
    base.update(overrides)
    return base


def job(**overrides):
    base = {
        "job_id": str(uuid.uuid4()),
        "state": "queued",
        "zone": "swarmdeck",
        "requires": {},
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize("has_specs", [False, True])
async def test_busy_zones_awaits_query_before_reading_rows(monkeypatch, has_specs):
    has_table = AsyncMock(return_value=has_specs)
    monkeypatch.setattr(roy_control, "_has_table", has_table)
    result = Mock()
    result.all.return_value = [
        SimpleNamespace(zone="swarmdeck", holder="roy-1"),
        SimpleNamespace(zone=None, holder="unassigned"),
    ]
    session = SimpleNamespace(execute=AsyncMock(return_value=result))

    zones = await roy_control._busy_zones(session)

    has_table.assert_awaited_once_with(session, "roy_job_specs")
    assert zones == ({"swarmdeck": "roy-1"} if has_specs else {})
    if has_specs:
        session.execute.assert_awaited_once()
        result.all.assert_called_once_with()
    else:
        session.execute.assert_not_called()
        result.all.assert_not_called()


async def test_list_jobs_with_specs_and_empty_queue(monkeypatch):
    has_table = AsyncMock(return_value=True)
    monkeypatch.setattr(roy_control, "_has_table", has_table)
    list_nodes = AsyncMock(return_value=[])
    monkeypatch.setattr(roy_control, "list_nodes", list_nodes)
    jobs_result = Mock()
    jobs_result.all.return_value = []
    busy_result = Mock()
    busy_result.all.return_value = []
    session = SimpleNamespace(execute=AsyncMock(side_effect=[jobs_result, busy_result]))

    response = await roy_control.list_jobs(session)

    assert response == {"schema_version": "0.2", "items": [], "next_cursor": None}
    assert session.execute.await_count == 2
    assert has_table.await_count == 2
    list_nodes.assert_awaited_once_with(session)
    jobs_result.all.assert_called_once_with()
    busy_result.all.assert_called_once_with()


def test_queue_reason_explains_idle_queue():
    assert roy_control.queue_reason(job(), [node()], {}) == "ждёт планировщика"


def test_queue_reason_reports_disabled_nodes():
    assert roy_control.queue_reason(job(), [node(enabled=False)], {}) == "нет включённых узлов"


def test_queue_reason_reports_busy_zone():
    assert roy_control.queue_reason(job(), [node()], {"swarmdeck": "roy-1"}) == (
        "зона занята: roy-1"
    )


def test_queue_reason_reports_full_slots():
    full = node(metrics={**node()["metrics"], "agents_running": 2})
    assert roy_control.queue_reason(job(), [full], {}) == "нет узла со свободным слотом"


def test_queue_reason_reports_missing_ram():
    small = node(metrics={**node()["metrics"], "ram_free_mb": 256})
    assert roy_control.queue_reason(job(requires={"ram_mb": 2048}), [small], {}) == (
        "не хватает RAM: нужно 2048 МБ"
    )


def test_queue_reason_keeps_owner_pauses_and_waits_clear():
    assert roy_control.queue_reason(job(state="paused"), [node()], {}) == "пауза владельца"
    assert roy_control.queue_reason(job(state="waiting"), [node()], {}) == "ждёт ответа владельца"
    assert roy_control.queue_reason(job(state="running"), [node()], {}) is None


def test_validate_flags_requires_every_screen():
    assert roy_control.validate_flags({screen: True for screen in roy_control.SCREENS}) == {
        screen: True for screen in roy_control.SCREENS
    }
    with pytest.raises(SwarmError) as error:
        roy_control.validate_flags({"monitor": True})
    assert error.value.code is ErrorCode.validation_error


def test_validate_flags_accepts_cost_enforcement_toggle():
    flags = {screen: True for screen in roy_control.SCREENS}
    flags[roy_control.COST_ENFORCEMENT_FLAG] = False
    assert roy_control.validate_flags(flags) == flags
    assert roy_control.validate_flags({screen: True for screen in roy_control.SCREENS}) == {
        screen: True for screen in roy_control.SCREENS
    }


def test_validate_settings_rejects_bad_budget_and_unknown_roles():
    good = {**roy_control.DEFAULT_SETTINGS}
    parsed = roy_control.validate_settings(good)
    assert parsed["budget_limit_usd"] == 100.0
    assert parsed["models"] == list(roy_control.DEFAULT_MODELS)
    with pytest.raises(SwarmError):
        roy_control.validate_settings({**good, "budget_limit_usd": -1})
    with pytest.raises(SwarmError):
        roy_control.validate_settings({**good, "role_permissions": {"owner": ["*"]}})


def test_read_log_chunk_reads_new_lines_and_resets_after_truncation(tmp_path: Path):
    log = tmp_path / "agent.log"
    log.write_text("one\ntwo\n", encoding="utf-8")
    lines, offset, reset = roy_control.read_log_chunk(log, 0)
    assert lines == ["one", "two"]
    assert reset is False
    assert offset == len("one\ntwo\n")

    with log.open("a", encoding="utf-8") as handle:
        handle.write("three\n")
    lines, offset, reset = roy_control.read_log_chunk(log, offset)
    assert lines == ["three"]
    assert reset is False

    log.write_text("fresh\n", encoding="utf-8")
    lines, offset, reset = roy_control.read_log_chunk(log, offset)
    assert reset is True
    assert lines == ["fresh"]
    assert offset == len("fresh\n")


def test_agent_log_path_refuses_paths_outside_agent_roots():
    assert roy_control.agent_log_path({"log_path": "/etc/passwd"}) is None
    inside = roy_control.agent_log_path({"log_path": "/srv/work/roy-x/agent.log"})
    assert inside == Path("/srv/work/roy-x/agent.log")

def test_openapi_contract_covers_wave3_screens():
    from fastapi import FastAPI

    from swarmdeck.api.routes import roy_control as route

    app = FastAPI()
    app.include_router(route.router)
    paths = app.openapi()["paths"]
    for path in (
        "/api/roy/status",
        "/api/roy/features",
        "/api/roy/settings",
        "/api/roy/nodes",
        "/api/roy/jobs",
        "/api/roy/agents",
        "/api/roy/audit",
        "/api/roy/events",
    ):
        assert path in paths
    assert "/api/roy/jobs/{job_id}/cancel" in paths
    assert "/api/roy/jobs/{job_id}/retry" in paths
    assert "/api/roy/agents/{agent_id}/pause" in paths


def test_settings_models_must_be_registry_models(monkeypatch, tmp_path):
    import json

    from swarmdeck.wire.errors import ErrorCode, SwarmError

    registry = tmp_path / "models.json"
    registry.write_text(json.dumps({"providers": {"zb": {"models": {"sonnet-5.5": {}}}, "ds": {"models": {"kimi-k3": {}}}}}))
    monkeypatch.setenv("ROY_MODELS_FILE", str(registry))
    ok = {**roy_control.DEFAULT_SETTINGS, "models": ["zb/sonnet-5.5", "ds/kimi-k3"]}
    assert roy_control.validate_settings(ok)["models"] == ["zb/sonnet-5.5", "ds/kimi-k3"]
    for bad in (["kimi-k3"], ["zb/sonnet-5.5", "flash"], ["zb/typo"]):
        with pytest.raises(SwarmError) as caught:
            roy_control.validate_settings({**roy_control.DEFAULT_SETTINGS, "models": bad})
        assert caught.value.code is ErrorCode.validation_error
        assert [item.field for item in caught.value.field_errors] == ["models"]
    monkeypatch.setenv("ROY_MODELS_FILE", str(tmp_path / "нет.json"))  # реестра нет — сохранение не блокируется
    assert roy_control.validate_settings({**roy_control.DEFAULT_SETTINGS, "models": ["flash"]})["models"] == ["flash"]
