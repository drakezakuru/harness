"""Переключатели возможностей: проверка списка, ревизия, аудит и безопасный старт без таблицы."""

import uuid

import pytest
from sqlalchemy import text

from swarmdeck.core.db import transaction
from swarmdeck.services import feature_switches as fs
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

ACTOR = uuid.UUID(int=0xFE)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.mark.parametrize("bad", ["search", ["nope"], ["search", "search"], [1], None, [["search"]]])
def test_validation_rejects_unknown_duplicate_and_non_list_values(bad):
    with pytest.raises(SwarmError) as error:
        fs.validate_disabled(bad)
    assert error.value.code is ErrorCode.validation_error


def test_validation_returns_names_in_the_canonical_order():
    assert fs.validate_disabled(["sandbox", "search"]) == ["search", "sandbox"]
    assert fs.validate_disabled([]) == []


def test_restart_is_needed_only_when_wanted_and_running_differ():
    switches = fs.FeatureSwitches(3, "2026-10-12T10:00:00Z", ("browser",))
    view = switches.as_dict(configured={"search": True, "browser": True, "sandbox": False}, running={"search": True, "browser": True, "sandbox": False})
    by_name = {item["feature"]: item for item in view["features"]}
    assert view["revision"] == "3"
    assert by_name["search"]["restart_needed"] is False
    assert by_name["browser"] == {"feature": "browser", "configured": True, "disabled_by_owner": True, "running": True, "restart_needed": True}
    assert by_name["sandbox"]["restart_needed"] is False  # не настроено и не запущено


async def test_changing_the_list_bumps_the_revision_and_writes_one_audit_row(sessionmaker):
    async with transaction(sessionmaker) as session:
        before = await fs.get_feature_switches(session)
        assert before.disabled == ()
        after = await fs.set_feature_switches(session, ["search"], expected_revision=before.revision, actor_id=ACTOR, correlation_id=uuid.uuid4())
    assert after.disabled == ("search",) and after.revision == before.revision + 1
    async with transaction(sessionmaker) as session:
        rows = (await session.execute(text("SELECT before_state, after_state FROM audit_log WHERE action = 'features.changed'"))).all()
    assert [(r.before_state, r.after_state) for r in rows] == [({"disabled": []}, {"disabled": ["search"]})]


async def test_the_same_list_changes_nothing_and_a_stale_revision_is_refused(sessionmaker):
    async with transaction(sessionmaker) as session:
        current = await fs.get_feature_switches(session)
        same = await fs.set_feature_switches(session, [], expected_revision=current.revision, actor_id=ACTOR, correlation_id=uuid.uuid4())
        assert same.revision == current.revision
        with pytest.raises(SwarmError) as stale:
            await fs.set_feature_switches(session, ["browser"], expected_revision=current.revision + 5, actor_id=ACTOR, correlation_id=uuid.uuid4())
    assert stale.value.code is ErrorCode.stale_revision
    async with transaction(sessionmaker) as session:
        assert (await session.execute(text("SELECT count(*) FROM audit_log WHERE action = 'features.changed'"))).scalar_one() == 0


async def test_startup_load_returns_the_saved_list_and_falls_back_to_empty_when_the_table_is_unavailable(sessionmaker):
    async with transaction(sessionmaker) as session:
        current = await fs.get_feature_switches(session)
        await fs.set_feature_switches(session, ["browser", "sandbox"], expected_revision=current.revision, actor_id=ACTOR, correlation_id=uuid.uuid4())
    assert await fs.load_disabled(sessionmaker) == frozenset({"browser", "sandbox"})
    def broken():
        raise RuntimeError("нет базы")

    assert await fs.load_disabled(broken) == frozenset()
