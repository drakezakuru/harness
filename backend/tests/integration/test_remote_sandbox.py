"""Песочница через службу хоста: спецификация проходит по сокету, политика хоста её сверяет, процесс Docker не трогает."""

import dataclasses
from pathlib import Path

import httpx
import pytest
from test_sandbox_actuator import IMAGE, create_coder_run, put_result

from swarmdeck.hostctl.sandbox_service import SandboxPolicy, build_sandbox_app
from swarmdeck.runtime.composite import CompositeActuator
from swarmdeck.runtime.containers import (
    ContainerCommandTimeout,
    ContainerRuntimeError,
    ContainerState,
)
from swarmdeck.runtime.remote_runtime import RemoteContainerRuntime, spec_from_json, spec_to_json
from swarmdeck.runtime.sandbox import SandboxActuator
from swarmdeck.services.recovery import ContainerInfo
from swarmdeck.testing.containers import FakeContainerRuntime

pytestmark = pytest.mark.pg
NET = "swarmdeck-agents"


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


def remote(fake, workroot, images=(IMAGE,), network=NET):
    policy = SandboxPolicy(images=frozenset(images), workroot=workroot, network=network)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=build_sandbox_app(fake, policy)), base_url="http://sandbox")
    return RemoteContainerRuntime(client=client), client


def actuator(sessionmaker, runtime, workroot):
    return SandboxActuator(
        sessionmaker, runtime, image_digest=IMAGE, network=NET, internal_networks=(NET,), workroot=workroot, gateway_url="http://172.30.0.1:8100",
    )


async def test_the_actuator_launches_and_finishes_through_the_host_service(sessionmaker, tmp_path):
    workroot = tmp_path / "work"
    started, candidate = await create_coder_run(sessionmaker)
    fake = FakeContainerRuntime()
    runtime, client = remote(fake, workroot)
    runner = actuator(sessionmaker, runtime, workroot)

    assert (await runner.launch(started, candidate)).kind == "started"
    ref = next(iter(fake.specs))
    spec = fake.specs[ref]
    assert spec.network == NET and spec.internal_networks == (NET,) and spec.image_digest == IMAGE
    assert (await runtime.inspect(ref)).status == "running"
    assert [c.physical_ref for c in await runner.list_containers()] == [ref]

    put_result(fake, ref, started, files=("a.py",))
    fake.set_state(ref, "exited", 0)
    assert started.run_id in (await runner.reap())["finished"]
    await client.aclose()


async def test_the_host_refuses_foreign_images_networks_and_workroots(sessionmaker, tmp_path):
    workroot = tmp_path / "work"
    started, candidate = await create_coder_run(sessionmaker)
    for kwargs in ({"images": ("evil@sha256:" + "e" * 64,)}, {"network": "other-net"}):
        fake = FakeContainerRuntime()
        runtime, client = remote(fake, workroot, **kwargs)
        out = await actuator(sessionmaker, runtime, workroot).launch(started, candidate)
        assert out.kind == "not_started" and not fake.specs
        await client.aclose()
    fake = FakeContainerRuntime()
    runtime, client = remote(fake, tmp_path / "elsewhere")
    assert (await actuator(sessionmaker, runtime, workroot).launch(started, candidate)).kind == "not_started" and not fake.specs
    await client.aclose()


async def test_inventory_is_limited_to_agent_containers_and_malformed_requests_are_rejected(tmp_path):
    fake = FakeContainerRuntime()
    runtime, client = remote(fake, tmp_path)
    with pytest.raises(ContainerRuntimeError):
        await runtime.list_by_label("com.docker.compose.project")  # чужие контейнеры хоста не перечисляются
    for path, body in (("/start", {"spec": {"image_digest": "x", "bogus": 1}}), ("/inspect", {"ref": 5}), ("/kill", []), ("/logs", {"ref": "a", "max_bytes": -1})):
        assert (await client.post(path, json=body)).status_code in (422, 403)
    assert (await client.post("/start", content=b"x" * 70000)).status_code == 413
    assert (await client.post("/nope", json={})).status_code == 404
    await client.aclose()


async def test_service_failures_become_runtime_errors_and_timeouts_stay_timeouts(tmp_path):
    slow, broken = "a" * 12, "b" * 12

    class Failing(FakeContainerRuntime):
        async def list_by_label(self, label):
            return [ContainerInfo(slow, "r1"), ContainerInfo(broken, "r2")]

        async def inspect(self, ref):
            raise ContainerCommandTimeout("t") if ref == slow else ContainerRuntimeError("boom")

    runtime, client = remote(Failing(), tmp_path)
    with pytest.raises(ContainerCommandTimeout):
        await runtime.inspect(slow)
    with pytest.raises(ContainerRuntimeError):
        await runtime.inspect(broken)
    await client.aclose()
    dead = RemoteContainerRuntime(str(tmp_path / "missing.sock"))
    with pytest.raises(ContainerRuntimeError):
        await dead.inspect("x")
    await dead.aclose()


async def test_spec_round_trip_is_lossless_and_strict(sessionmaker, tmp_path):
    workroot = tmp_path / "work"
    started, candidate = await create_coder_run(sessionmaker)
    fake = FakeContainerRuntime()
    await actuator(sessionmaker, fake, workroot).launch(started, candidate)
    spec = next(iter(fake.specs.values()))
    assert spec_from_json(spec_to_json(spec)) == spec
    broken = spec_to_json(spec)
    broken["mounts"][0]["extra"] = 1
    with pytest.raises(ValueError):
        spec_from_json(broken)
    with pytest.raises(ValueError):
        spec_from_json({**spec_to_json(spec), "argv": "python"})
    with pytest.raises(ValueError):
        spec_from_json({k: v for k, v in spec_to_json(spec).items() if k != "env"})
    assert dataclasses.is_dataclass(spec) and isinstance(spec.workroot, Path)


async def test_the_composite_routes_coder_to_the_sandbox_and_everything_else_in_process(sessionmaker, tmp_path):
    calls = []

    class Marker:
        def __init__(self, name):
            self.name = name

        async def launch(self, started, candidate):
            calls.append((self.name, candidate.role))
            return "ok"

        async def kill(self, ref):
            calls.append((self.name, ref))
            return True

    composite = CompositeActuator(Marker("proc"), Marker("box"))
    for role in ("coder", "researcher", "finder"):
        await composite.launch(None, type("C", (), {"role": role})())
    await composite.kill("inproc:1")
    await composite.kill("abcdef123456")
    assert calls == [("box", "coder"), ("proc", "researcher"), ("proc", "finder"), ("proc", "inproc:1"), ("box", "abcdef123456")]


async def test_the_root_service_only_touches_agent_containers(sessionmaker, tmp_path):
    workroot = tmp_path / "work"
    started, candidate = await create_coder_run(sessionmaker)
    fake = FakeContainerRuntime()
    runtime, client = remote(fake, workroot)
    assert (await actuator(sessionmaker, runtime, workroot).launch(started, candidate)).kind == "started"
    agent = next(iter(fake.specs))
    foreign = "f" * 12  # чужой контейнер хоста (например, postgres): без метки агента
    fake.states[foreign] = ContainerState("running")

    assert (await runtime.inspect(foreign)).status == "missing"  # даже факт существования не раскрывается
    assert await runtime.kill(foreign) is True and await runtime.remove(foreign) is True
    assert fake.states[foreign].status == "running"  # ничего не тронуто
    assert (await runtime.inspect(agent)).status == "running"
    for bad in ("postgres", "ab", agent[:6]):  # имена и короткие префиксы не принимаются
        assert (await runtime.inspect(bad)).status == "missing"
    assert await runtime.remove(agent) is True and agent not in fake.states
    await client.aclose()


async def test_transport_failures_after_the_request_left_are_unknown_not_refusals(tmp_path):
    import httpx

    class Reset(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            raise httpx.ReadError("соединение разорвано", request=request)

    class Refused(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            raise httpx.ConnectError("нет службы", request=request)

    reset = RemoteContainerRuntime(client=httpx.AsyncClient(transport=Reset(), base_url="http://sandbox"))
    with pytest.raises(ContainerCommandTimeout):
        await reset.inspect("a" * 12)  # запрос мог исполниться: исход неизвестен
    refused = RemoteContainerRuntime(client=httpx.AsyncClient(transport=Refused(), base_url="http://sandbox"))
    with pytest.raises(ContainerRuntimeError) as definite:
        await refused.inspect("a" * 12)
    assert not isinstance(definite.value, ContainerCommandTimeout)  # до службы не дошло: эффекта нет


async def test_the_inventory_accepts_a_run_label_but_only_in_the_agent_namespace(tmp_path):
    import uuid

    fake = FakeContainerRuntime()
    runtime, client = remote(fake, tmp_path)
    assert await runtime.list_by_label(f"swarmdeck.run_id={uuid.uuid4()}") == []
    assert await runtime.list_by_label("swarmdeck.run_id") == []
    for bad in ("swarmdeck.run_id=not-a-uuid", "com.docker.compose.project", "swarmdeck.run_id=" + "0" * 40):
        with pytest.raises(ContainerRuntimeError):
            await runtime.list_by_label(bad)
    await client.aclose()
