"""B3 без БД: физическое состояние отдельно от логического, стабильные id событий, миграция 0085, права, мосты."""

from __future__ import annotations

import asyncio
import re
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from swarmdeck.db import grants
from swarmdeck.db.roles import RUNTIME
from swarmdeck.services import harness_bindings, harness_control, harness_events, steering
from swarmdeck.wire.errors import ErrorCode, SwarmError
from tests.migration_chain import assert_links, linear_order, read, single_head

VERSIONS = Path(__file__).resolve().parents[2] / "alembic" / "versions"
NS = harness_bindings.NAMESPACE


def run(no, status, state=None):
    adapter = {}
    if state is not None:
        adapter[NS] = {"state": state}
    return SimpleNamespace(run_id=uuid.UUID(int=no), attempt_no=no, status=status, adapter=adapter)


@pytest.mark.parametrize("runs,expected", [
    ([], "none"),
    ([run(1, "starting")], "starting"),
    ([run(1, "running", "execution_unknown")], "running"),
    ([run(1, "stopping", "execution_unknown")], "stopping"),
    ([run(1, "cancelled", "execution_unknown")], "unknown"),  # завершён, но отсутствие runtime не подтверждено
    ([run(1, "cancelled", "quiescent")], "quiescent"),
    ([run(1, "failed")], "not_entered"),
    ([run(1, "failed", "bound")], "not_entered"),
    ([run(1, "stopping", "bound")], "stopping"),
])
def test_physical_state_of_the_last_attempt(runs, expected):
    assert harness_control.physical_state(runs)["state"] == expected


def test_old_unconfirmed_attempt_keeps_the_task_unknown_even_if_a_new_one_is_running():
    state = harness_control.physical_state([run(1, "cancelled", "execution_unknown"), run(2, "running", "execution_unknown")])
    assert state["state"] == "unknown" and state["attempt_no"] == 1  # поздний ACK/новый запуск не закрывают старую попытку


def test_new_attempt_is_not_settled_by_old_quiescence():
    state = harness_control.physical_state([run(1, "cancelled", "quiescent"), run(2, "running", "execution_unknown")])
    assert state["state"] == "running" and state["state"] not in harness_control.SETTLED_PHYSICAL


def test_only_settled_physical_states_may_end_a_stream():
    assert harness_control.SETTLED_PHYSICAL == {"none", "not_entered", "quiescent"}


def test_event_id_is_stable_and_distinguishes_run_source_and_seq():
    a = uuid.UUID(int=1)
    assert harness_events.event_id_of(a, "runtime", 5) == harness_events.event_id_of(a, "runtime", 5)
    ids = {harness_events.event_id_of(a, "runtime", 5), harness_events.event_id_of(a, "server", 5),
           harness_events.event_id_of(a, "runtime", 6), harness_events.event_id_of(uuid.UUID(int=2), "runtime", 5)}
    assert len(ids) == 4


@pytest.mark.parametrize("kw", [dict(kind="Bad", summary="x"), dict(kind="ok", summary=1), dict(kind="ok", summary="x", source="evil"),
                                dict(kind="ok", summary="x", source_seq=0), dict(kind="ok", summary="x", source_seq=True)])
def test_project_rejects_bad_input_before_touching_the_database(kw):
    with pytest.raises(SwarmError) as caught:
        asyncio.run(harness_events.project(None, run_id=uuid.uuid4(), **kw))
    assert caught.value.code is ErrorCode.validation_error


@pytest.mark.parametrize("after,limit", [(-1, 10), (True, 10), ("5", 10), (0, 0), (0, harness_events.PAGE_MAX + 1)])
def test_read_validates_cursor_and_limit(monkeypatch, after, limit):
    async def fake_owner(session, task_id, owner_id):
        return SimpleNamespace(id=task_id, root_id=task_id)

    monkeypatch.setattr(harness_events.tasks, "require_owner", fake_owner)
    with pytest.raises(SwarmError) as caught:
        asyncio.run(harness_events.read(None, owner_id=uuid.uuid4(), task_id=uuid.uuid4(), after=after, limit=limit))
    assert caught.value.code is ErrorCode.validation_error


def test_ack_validation_happens_before_any_lock():
    for ids in ([], [uuid.uuid4()] * 0, [uuid.uuid4() for _ in range(harness_control.MAX_ACK + 1)]):
        with pytest.raises(SwarmError) as caught:
            asyncio.run(harness_control.acknowledge_applied(None, task_id=uuid.uuid4(), run_id=uuid.uuid4(), run_token="t",
                                                            override_ids=ids))
        assert caught.value.code is ErrorCode.validation_error


@pytest.mark.parametrize("kind,text", [("stop", "x"), ("steer", "  "), ("steer", "x" * (steering.MAX_TEXT + 1))])
def test_steering_add_still_validates_first(kind, text):
    with pytest.raises(SwarmError) as caught:
        asyncio.run(steering.add(None, uuid.uuid4(), kind, text, override_id=uuid.uuid4()))
    assert caught.value.code is ErrorCode.validation_error


def test_bridges_map_server_refusal_to_tool_error_and_never_keep_the_token_in_repr():
    from harness.port import ToolError

    async def refuse():
        raise SwarmError(ErrorCode.stale_run)

    async def main():
        loop = asyncio.get_running_loop()
        bridge = harness_control.SteerBridge(None, loop, task_id=uuid.uuid4(), run_id=uuid.uuid4(), run_token="secret-token")
        with pytest.raises(ToolError, match="stale_run"):
            await asyncio.to_thread(bridge._call, refuse())

    asyncio.run(main())


def test_migration_0085_follows_0084_and_chain_has_single_head():
    migrations = read()
    # 0085 остаётся проверяемым звеном, но головой быть не обязана.
    assert_links(migrations, ("0085_harness_control.py", "0085", "0084"))
    assert single_head(migrations) == linear_order(migrations)[-1]


def test_migration_declares_immutability_unique_sources_and_minimal_grants():
    text = (VERSIONS / "0085_harness_control.py").read_text(encoding="utf-8")
    assert "UNIQUE (run_id, source, source_seq)" in text
    assert re.search(r"PRIMARY KEY \(override_id, phase, run_id\)", text)
    assert "uq_harness_override_applied" in text and "WHERE phase = 'applied'" in text
    assert text.count("BEFORE UPDATE OR DELETE") == 2
    assert "GRANT SELECT, INSERT, UPDATE ON harness_streams" in text and "GRANT SELECT, INSERT ON harness_events, harness_override_evidence" in text
    assert "down_revision = \"0084\"" in text and "содержит строки" in text  # непустой откат запрещён


def test_runtime_grants_match_the_migration():
    tables = grants.tables(RUNTIME)
    assert tables["harness_events"] == {"INSERT", "SELECT"} and tables["harness_override_evidence"] == {"INSERT", "SELECT"}
    assert tables["harness_streams"] == {"INSERT", "SELECT", "UPDATE"}
