"""HTTP-служба песочниц hostctl: отказы разбора, чужие контейнеры, логи, сокет группы."""


import httpx
import pytest

from swarmdeck.hostctl import sandbox_service
from swarmdeck.hostctl.sandbox_service import SandboxPolicy, bind_group_socket, build_sandbox_app
from swarmdeck.runtime.containers import ContainerState
from swarmdeck.services.recovery import ContainerInfo
from swarmdeck.testing.containers import FakeContainerRuntime

AGENT = "a" * 12
FOREIGN = "f" * 12
RUN = "12345678-1234-1234-1234-123456789abc"


class Fake(FakeContainerRuntime):
    async def list_by_label(self, label):
        return [ContainerInfo(AGENT, RUN)]

    async def logs_tail(self, ref, max_bytes):
        return f"хвост:{ref}:{max_bytes}"


@pytest.fixture
async def client(tmp_path):
    policy = SandboxPolicy(images=frozenset(), workroot=tmp_path)
    fake = Fake()
    fake.states[AGENT] = ContainerState("running")
    fake.states[FOREIGN] = ContainerState("running")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=build_sandbox_app(fake, policy)), base_url="http://s") as http:
        yield http, fake


@pytest.mark.parametrize("path", ["/start", "/inspect", "/kill", "/remove", "/list", "/logs"])
async def test_invalid_json_and_non_object_bodies_are_422(client, path):
    http, _ = client
    assert (await http.post(path, content=b"{not json")).status_code == 422
    assert (await http.post(path, json=[1])).status_code == 422


@pytest.mark.parametrize("path", ["/kill", "/remove", "/inspect"])
async def test_ref_must_be_a_string(client, path):
    http, _ = client
    for body in ({}, {"ref": 5}, {"ref": None}):
        assert (await http.post(path, json=body)).status_code == 422


@pytest.mark.parametrize("limit", [-1, 64 * 1024 + 1, True, "10", None])
async def test_logs_limit_is_bounded_integer(client, limit):
    http, _ = client
    assert (await http.post("/logs", json={"ref": AGENT, "max_bytes": limit})).status_code == 422


async def test_logs_only_for_agent_containers(client):
    http, _ = client
    ok = await http.post("/logs", json={"ref": AGENT, "max_bytes": 100})
    assert ok.json() == {"text": f"хвост:{AGENT}:100"}
    foreign = await http.post("/logs", json={"ref": FOREIGN, "max_bytes": 100})
    assert foreign.json() == {"text": ""}


async def test_list_accepts_agent_label_forms_only(client):
    http, _ = client
    for label in ("swarmdeck.run_id", f"swarmdeck.run_id={RUN}"):
        reply = await http.post("/list", json={"label": label})
        assert reply.json() == {"containers": [{"ref": AGENT, "run_id": RUN}]}
    for label in ("swarmdeck.run_id=x", "other", 5, None):
        assert (await http.post("/list", json={"label": label})).status_code == 403


async def test_runtime_failure_is_502_without_details(tmp_path):
    from swarmdeck.runtime.containers import ContainerRuntimeError

    class Broken(Fake):
        async def logs_tail(self, ref, max_bytes):
            raise ContainerRuntimeError("секретная причина")

    policy = SandboxPolicy(images=frozenset(), workroot=tmp_path)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=build_sandbox_app(Broken(), policy)), base_url="http://s") as http:
        reply = await http.post("/logs", json={"ref": AGENT, "max_bytes": 10})
    assert reply.status_code == 502 and reply.json() == {"error": "refused"}


def test_bind_group_socket_creates_group_socket_and_replaces_stale_one(tmp_path, monkeypatch):
    chowned = []
    monkeypatch.setattr(sandbox_service.os, "chown", lambda path, uid, gid: chowned.append((str(path), uid)))
    path = tmp_path / "h.sock"
    first = bind_group_socket(path, "root")
    assert path.is_socket() and (path.stat().st_mode & 0o777) == 0o660
    assert chowned == [(str(path), 0)] and first.getblocking() is False
    first.close()
    second = bind_group_socket(path, "root")
    assert path.is_socket()
    second.close()


def test_bind_group_socket_refuses_regular_file_and_unknown_group(tmp_path):
    regular = tmp_path / "file"
    regular.write_text("x")
    with pytest.raises(FileExistsError):
        bind_group_socket(regular, "root")
    assert regular.read_text() == "x"
    with pytest.raises(KeyError):
        bind_group_socket(tmp_path / "other.sock", "нет-такой-группы-swarmdeck")
