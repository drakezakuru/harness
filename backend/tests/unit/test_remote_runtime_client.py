"""RemoteContainerRuntime: разбор ответов службы песочниц и классификация сбоев транспорта."""

import httpx
import pytest

from swarmdeck.runtime.containers import (
    ContainerCommandTimeout,
    ContainerRuntimeError,
    ContainerState,
)
from swarmdeck.runtime.remote_runtime import RemoteContainerRuntime


def runtime(handler):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://sandbox")
    return RemoteContainerRuntime(client=client)


def reply(status=200, body=None, *, content=None):
    return lambda request: httpx.Response(status, json=body) if content is None else httpx.Response(status, content=content)


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (httpx.ConnectError("x"), ContainerRuntimeError),
        (httpx.ReadTimeout("x"), ContainerCommandTimeout),
        (httpx.RemoteProtocolError("x"), ContainerCommandTimeout),
        (httpx.TooManyRedirects("x"), ContainerRuntimeError),
    ],
)
async def test_transport_failures_are_classified_by_whether_the_request_could_have_run(exc, kind):
    def boom(request):
        raise exc

    with pytest.raises(kind) as info:
        await runtime(boom).kill("a" * 12)
    # неизвестный исход — подкласс общей ошибки, но «не дошло» им быть не должно
    assert isinstance(info.value, ContainerCommandTimeout) is (kind is ContainerCommandTimeout)


async def test_http_status_json_and_shape_errors():
    with pytest.raises(ContainerCommandTimeout):
        await runtime(reply(504, {})).kill("r")
    with pytest.raises(ContainerRuntimeError, match="HTTP 403"):
        await runtime(reply(403, {})).kill("r")
    with pytest.raises(ContainerRuntimeError, match="не JSON"):
        await runtime(reply(content=b"<html>")).kill("r")
    with pytest.raises(ContainerRuntimeError, match="некорректный ответ"):
        await runtime(reply(200, [1])).kill("r")


async def test_kill_and_remove_need_literal_true():
    assert await runtime(reply(200, {"ok": True})).kill("r") is True
    assert await runtime(reply(200, {"ok": "yes"})).remove("r") is False
    assert await runtime(reply(200, {})).remove("r") is False


async def test_start_requires_a_string_ref():
    import tempfile
    from pathlib import Path

    from tests.unit.test_hostctl_sandbox_runtime import sandbox_spec  # noqa: PLC0415

    with tempfile.TemporaryDirectory() as tmp:
        spec = sandbox_spec(Path(tmp))
        assert await runtime(reply(200, {"ref": "abc"})).start(spec) == "abc"
        with pytest.raises(ContainerRuntimeError, match="ссылку"):
            await runtime(reply(200, {"ref": 5})).start(spec)


@pytest.mark.parametrize(
    "body",
    [
        {"status": "weird", "exit_code": None},
        {"status": "exited", "exit_code": True},
        {"status": "exited", "exit_code": "1"},
        {},
    ],
)
async def test_inspect_rejects_unknown_status_and_non_integer_exit_code(body):
    with pytest.raises(ContainerRuntimeError, match="состояние"):
        await runtime(reply(200, body)).inspect("r")


async def test_inspect_accepts_valid_state():
    state = await runtime(reply(200, {"status": "exited", "exit_code": 3})).inspect("r")
    assert state == ContainerState("exited", 3)


async def test_list_by_label_parses_and_rejects_malformed_inventory():
    ok = await runtime(reply(200, {"containers": [{"ref": "a1", "run_id": "r1"}, {"ref": "b2"}]})).list_by_label("swarmdeck.run_id")
    assert [(item.physical_ref, item.run_id) for item in ok] == [("a1", "r1"), ("b2", None)]
    for body in ({"containers": "x"}, {"containers": [{"run_id": "r"}]}, {"containers": [5]}, {}):
        with pytest.raises(ContainerRuntimeError, match="инвентарь"):
            await runtime(reply(200, body)).list_by_label("swarmdeck.run_id")


async def test_logs_tail_requires_text():
    assert await runtime(reply(200, {"text": "хвост"})).logs_tail("r", 10) == "хвост"
    with pytest.raises(ContainerRuntimeError, match="логи"):
        await runtime(reply(200, {"text": 5})).logs_tail("r", 10)


async def test_aclose_closes_client():
    client = httpx.AsyncClient(transport=httpx.MockTransport(reply(200, {})), base_url="http://sandbox")
    await RemoteContainerRuntime(client=client).aclose()
    assert client.is_closed
