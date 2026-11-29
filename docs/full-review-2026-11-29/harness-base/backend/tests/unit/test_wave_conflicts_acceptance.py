"""Приёмка a14-wave-conflicts: волновой гейт и правило «файл за одним агентом».

Два критерия задания закреплены здесь явно:
- волна 2 при failed волне 1 отклоняется (и не ставится, и не стартует);
- две заявки на один файл → вторая `deferred` с причиной и владельцем зоны.
"""

import dataclasses
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from swarmdeck.services import integrator_queue as iq
from swarmdeck.services import roy_master as rm
from swarmdeck.services.artifacts import ArtifactStorage
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=701)
INTEGRATOR = uuid.UUID(int=702)

FULL_REPORT = """# Отчёт агента

## Что сделано
- оба пункта задания

## Созданные и изменённые файлы
- backend/swarmdeck/services/foo.py — новый сервис

## Точки подключения
- services/jobs.py, build_registry: registry["foo"] = JobSpec(foo)

## Миграции
Не требуются.

## Команды проверки
- `pytest backend/tests/test_foo.py -q` → 3 passed

## Что не вышло
Ничего, всё получилось.
"""


def _clock() -> datetime:
    return datetime(2026, 10, 19, 12, 0, tzinfo=UTC)


def _integrate_all(state: Path) -> None:
    chain = rm.load_chain(state)
    waves = tuple(
        dataclasses.replace(wave, status=rm.INTEGRATED, updated_at=_clock().isoformat())
        for wave in chain.waves
    )
    rm._save_chain(state, rm.Chain(waves=waves))


@pytest.fixture
def storage(tmp_path):
    return ArtifactStorage(tmp_path / "store")


async def _submit(sessionmaker, storage, *, agent: str, files: tuple[str, ...]):
    return await iq.submit(
        sessionmaker,
        storage,
        owner_id=OWNER,
        created_by=INTEGRATOR,
        agent=agent,
        report=FULL_REPORT,
        files=files,
    )


# --- критерий 1: волна 2 при failed волне 1 отклоняется ------------------------------------------------


def test_register_wave_two_rejected_when_wave_one_failed(tmp_path):
    state = tmp_path / "state"
    first = rm.register_wave(state, name="волна-1", agents=["roy-a"], now=_clock)
    rm.start_wave(state, first.wave_id, now=_clock)
    rm.fail_wave(state, first.wave_id, reason="красный прогон", now=_clock)

    with pytest.raises(SwarmError) as err:
        rm.register_wave(state, name="волна-2", agents=["roy-b"], now=_clock)

    assert err.value.code is ErrorCode.state_conflict
    assert "failed" in (err.value.message or "")
    assert [wave.name for wave in rm.load_chain(state).waves] == ["волна-1"]


def test_forced_wave_two_does_not_start_while_wave_one_failed(tmp_path):
    """Защита в глубину: даже пришедшая извне pending-волна 2 не стартует после failed волны 1."""
    state = tmp_path / "state"
    first = rm.register_wave(state, name="волна-1", agents=["roy-a"], now=_clock)
    rm.start_wave(state, first.wave_id, now=_clock)
    failed = rm.fail_wave(state, first.wave_id, reason="агенты легли", now=_clock)
    forced = rm.Wave(
        wave_id="forced-wave-2",
        name="волна-2",
        seq=2,
        status=rm.PENDING,
        agents=(rm.AgentSlot("roy-b"),),
        created_at=_clock().isoformat(),
        updated_at=_clock().isoformat(),
    )
    rm._save_chain(state, rm.Chain(waves=(failed, forced)))

    with pytest.raises(SwarmError) as err:
        rm.start_wave(state, forced.wave_id, now=_clock)

    assert err.value.code is ErrorCode.state_conflict
    assert "failed" in (err.value.message or "")
    assert rm.get_wave(rm.load_chain(state), forced.wave_id).status == rm.PENDING


def test_wave_two_registers_after_wave_one_integrated(tmp_path):
    state = tmp_path / "state"
    rm.register_wave(state, name="волна-1", agents=["roy-a"], now=_clock)
    _integrate_all(state)

    second = rm.register_wave(state, name="волна-2", agents=["roy-b"], now=_clock)

    assert second.seq == 2 and second.status == rm.PENDING


# --- критерий 2: две заявки на один файл → вторая deferred ---------------------------------------------


def test_preflight_defers_second_claim_with_owner_and_reason():
    verdict = iq.preflight(
        ["backend/swarmdeck/services/shared.py", "backend/b.py"],
        [("agent-a", ["backend/swarmdeck/services/shared.py"])],
    )

    assert verdict["status"] == iq.DEFERRED
    assert verdict["blocker"] == "agent-a"
    assert "agent-a" in verdict["reason"] and "backend/swarmdeck/services/shared.py" in verdict["reason"]


def test_wave_claim_plan_defers_second_agent_and_points_to_submodule(tmp_path):
    state = tmp_path / "state"
    wave = rm.register_wave(
        state,
        name="волна-1",
        agents=["roy-a", "roy-b"],
        files={
            "roy-a": ["backend/swarmdeck/services/shared.py"],
            "roy-b": ["backend/swarmdeck/services/shared.py"],
        },
        now=_clock,
    )

    decisions = {decision.agent: decision for decision in rm.wave_claim_plan(wave)}
    assert decisions["roy-a"].status == rm.PENDING
    assert decisions["roy-b"].status == "deferred"
    assert decisions["roy-b"].blocker == "roy-a"
    assert "подмодул" in (decisions["roy-b"].reason or "")


async def test_queue_defers_second_submission_on_same_file(sessionmaker, storage):
    first = await _submit(sessionmaker, storage, agent="agent-a", files=("backend/shared.py",))
    second = await _submit(
        sessionmaker, storage, agent="agent-b", files=("backend/shared.py", "backend/b.py")
    )

    assert first["status"] == iq.PENDING
    assert second["status"] == iq.DEFERRED
    assert first["entry_id"] in second["reason"]
    assert "backend/shared.py" in second["reason"]
    assert "кто раньше встал в очередь" in second["reason"]


async def test_queue_deferred_zone_stays_with_its_owner(sessionmaker, storage):
    """Правило «файл за одним агентом»: зона deferred-заявки тоже не отдаётся третьему агенту."""
    await _submit(sessionmaker, storage, agent="agent-a", files=("backend/shared.py",))
    deferred = await _submit(
        sessionmaker, storage, agent="agent-b", files=("backend/shared.py", "backend/b.py")
    )
    third = await _submit(sessionmaker, storage, agent="agent-c", files=("backend/b.py",))

    assert deferred["status"] == iq.DEFERRED
    assert third["status"] == iq.DEFERRED
    assert deferred["entry_id"] in third["reason"]