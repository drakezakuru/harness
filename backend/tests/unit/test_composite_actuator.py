"""CompositeActuator: маршрутизация по роли и ссылке, слияние результатов частей."""

from types import SimpleNamespace

import pytest

from swarmdeck.runtime.composite import SANDBOX_REQUIRED_ROLES, CompositeActuator
from swarmdeck.services.recovery import ContainerInfo


class Part:
    def __init__(self, name, reap=None, renew=0, live=(), containers=(), kill=True):
        self.name, self._reap, self._renew, self._live, self._containers, self._kill = name, reap or {}, renew, list(live), list(containers), kill
        self.launched, self.killed, self.stopped = [], [], False

    async def launch(self, started, candidate):
        self.launched.append(candidate.role)
        return self.name

    async def reap(self):
        return self._reap

    async def renew(self):
        return self._renew

    def live_run_ids(self):
        return self._live

    async def shutdown(self):
        self.stopped = True

    async def list_containers(self):
        return self._containers

    async def kill(self, ref):
        self.killed.append(ref)
        return self._kill


@pytest.mark.parametrize(("role", "expected"), [("coder", "sandbox"), ("researcher", "inproc"), ("finder", "inproc"), ("reviewer", "inproc")])
async def test_launch_routes_only_coder_to_sandbox(role, expected):
    inproc, sandbox = Part("inproc"), Part("sandbox")
    composite = CompositeActuator(inproc, sandbox)
    assert await composite.launch(object(), SimpleNamespace(role=role)) == expected
    assert (inproc.launched, sandbox.launched) == (([role], []) if expected == "inproc" else ([], [role]))


async def test_reap_merges_all_keys_from_both_parts():
    inproc = Part("i", reap={"stopped": ["a"], "extra": ["x"]})
    sandbox = Part("s", reap={"stopped": ["b"], "finished": ["c"]})
    merged = await CompositeActuator(inproc, sandbox).reap()
    assert merged == {"stopped": ["a", "b"], "released": [], "finished": ["c"], "extra": ["x"]}


async def test_renew_sums_and_live_ids_come_only_from_in_process():
    composite = CompositeActuator(Part("i", renew=2, live=["r1"]), Part("s", renew=3, live=["r2"]))
    assert await composite.renew() == 5
    assert composite.live_run_ids() == ["r1"]


async def test_shutdown_stops_only_in_process_cycles():
    inproc, sandbox = Part("i"), Part("s")
    await CompositeActuator(inproc, sandbox).shutdown()
    assert inproc.stopped and not sandbox.stopped


async def test_containers_are_listed_from_both_and_kill_is_routed_by_prefix():
    one, two = ContainerInfo("inproc:1", "r1"), ContainerInfo("abc123abc123", "r2")
    inproc, sandbox = Part("i", containers=[one], kill=True), Part("s", containers=[two], kill=False)
    composite = CompositeActuator(inproc, sandbox)
    assert await composite.list_containers() == [one, two]
    assert await composite.kill("inproc:1") is True
    assert await composite.kill("abc123abc123") is False
    assert (inproc.killed, sandbox.killed) == (["inproc:1"], ["abc123abc123"])


# --- F-06 (ревью 2026-10-17): sandbox.exec без изоляции — отказ, а не запуск на хосте ---


def _candidate(role):
    return SimpleNamespace(role=role)


def _started():
    return SimpleNamespace(run_id="run-1")


@pytest.mark.parametrize(
    "role",
    sorted(SANDBOX_REQUIRED_ROLES - {"coder"}),  # coder-clean, integrator, qa-runner, gd-balancer, …
)
async def test_a_sandbox_exec_role_the_sandbox_cannot_run_is_refused_not_run_on_the_host(role):
    inproc, sandbox = Part("inproc"), Part("sandbox")
    outcome = await CompositeActuator(inproc, sandbox).launch(_started(), _candidate(role))
    assert outcome.kind == "not_started" and "изоляц" in (outcome.reason or "")
    assert inproc.launched == [] and sandbox.launched == []


async def test_without_a_sandbox_even_the_coder_is_refused_not_run_on_the_host():
    inproc = Part("inproc")
    outcome = await CompositeActuator(inproc, None).launch(_started(), _candidate("coder"))
    assert outcome.kind == "not_started"
    assert inproc.launched == []


async def test_without_a_sandbox_plain_roles_still_run_in_process():
    inproc = Part("inproc")
    outcome = await CompositeActuator(inproc, None).launch(_started(), _candidate("researcher"))
    assert outcome == "inproc" and inproc.launched == ["researcher"]


async def test_every_sandbox_exec_role_is_either_sandboxed_or_refused():
    from swarmdeck.services.capabilities import ROLE_CAPABILITIES

    matrix_roles = {role for role, caps in ROLE_CAPABILITIES.items() if "sandbox.exec" in caps}
    assert matrix_roles == SANDBOX_REQUIRED_ROLES  # множество выведено из матрицы, не забыто при новых ролях
    for role in matrix_roles:
        inproc, sandbox = Part("inproc"), Part("sandbox")
        outcome = await CompositeActuator(inproc, sandbox).launch(_started(), _candidate(role))
        if role in ("coder",):
            assert outcome == "sandbox" and inproc.launched == []
        else:
            assert outcome.kind == "not_started" and inproc.launched == []


async def test_reap_renew_containers_and_kill_work_without_a_sandbox():
    inproc = Part("i", reap={"stopped": ["a"]}, renew=2, containers=[ContainerInfo("inproc:1", "r1")])
    composite = CompositeActuator(inproc, None)
    assert await composite.reap() == {"stopped": ["a"], "released": [], "finished": []}
    assert await composite.renew() == 2
    assert len(await composite.list_containers()) == 1
    assert await composite.kill("abc123abc123") is False  # контейнер без песочницы — доказанный отказ
