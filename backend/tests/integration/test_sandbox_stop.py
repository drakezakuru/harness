"""СТОП и песочницы: участник `sandbox_actuator` подтверждает по инвентарю Docker, а не по памяти процесса."""

import pytest
from test_runtime_stop import barrier_of, configure_others, lead, request_stop
from test_worker import Models, build, prepare

from swarmdeck.runtime.stop_participant import SANDBOX_PARTICIPANT
from swarmdeck.services.recovery import ContainerInfo
from swarmdeck.wire.c15_system import AckState

pytestmark = pytest.mark.pg
RUN = "11111111-1111-1111-1111-111111111111"


class FakeSandbox:
    def __init__(self, containers):
        self.containers, self.shutdowns, self.broken = list(containers), 0, False

    async def list_containers(self):
        if self.broken:
            raise RuntimeError("docker недоступен")
        return list(self.containers)

    async def shutdown(self):
        self.shutdowns += 1
        self.containers.clear()


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def started_participant(sessionmaker, tmp_path, sandbox):
    await prepare(sessionmaker)
    worker, _ = build(sessionmaker, tmp_path, Models())
    await lead(worker)
    participant = worker.stop_participant
    participant._sandbox = sandbox
    clock = [0.0]
    participant._clock = lambda: clock[0]
    participant._grace = 8.0
    await configure_others(sessionmaker)  # gateway + sandbox_actuator уже настроены как «чужие»
    await participant.start()
    return participant, clock


def ack_of(barrier):
    return next(a for a in barrier.acks if a.participant == SANDBOX_PARTICIPANT)


async def test_running_containers_make_the_ack_degraded_then_they_are_removed_after_the_grace_period(sessionmaker, tmp_path):
    sandbox = FakeSandbox([ContainerInfo("a" * 12, RUN)])
    participant, clock = await started_participant(sessionmaker, tmp_path, sandbox)
    await request_stop(sessionmaker)
    try:
        await participant.tick()
        ack = ack_of(await barrier_of(sessionmaker))
        assert ack.state is AckState.degraded and ack.pending_refs == [RUN] and sandbox.shutdowns == 0
        clock[0] = 9.0
        await participant.tick()
        ack = ack_of(await barrier_of(sessionmaker))
        assert sandbox.shutdowns == 1 and ack.state is AckState.stopped and ack.pending_refs == []
    finally:
        await participant.aclose()


async def test_an_unreadable_inventory_never_reports_stopped(sessionmaker, tmp_path):
    sandbox = FakeSandbox([])
    sandbox.broken = True
    participant, _ = await started_participant(sessionmaker, tmp_path, sandbox)
    await request_stop(sessionmaker)
    try:
        await participant.tick()
        acks = [a for a in (await barrier_of(sessionmaker)).acks if a.participant == SANDBOX_PARTICIPANT]
        assert all(a.state is not AckState.stopped for a in acks)
    finally:
        await participant.aclose()
