"""Оборванный клиент на уровне ASGI: сервер обязан остановить поток к источнику и учесть вызов как unknown/cancelled."""

import asyncio
import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.gateway.models import StaticSources
from swarmdeck.gateway.relay import Gateway
from swarmdeck.testing.asgi import DisconnectingCall
from swarmdeck.testing.gateway import (
    DONE,
    SSE_HEADERS,
    Upstream,
    chat_body,
    paid_spec,
    snapshot,
    source_of,
    sse_delta,
    sse_usage,
)
from swarmdeck.testing.runs import start_run

pytestmark = pytest.mark.pg

FIRST = sse_delta("первый")


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
async def stack(sessionmaker):
    upstream = Upstream()
    gateway = Gateway(sessionmaker, StaticSources(source_of(paid_spec())), transport=upstream.transport())
    app = create_app(sessionmaker, FixedOwnerAuthenticator(uuid.UUID(int=5)), gateway=gateway)
    run = await start_run(sessionmaker, capabilities=("llm.paid",))
    yield app, gateway, upstream, run
    await gateway.registry.wait_idle(5)
    await gateway.aclose()


def request_headers(run):
    return {"authorization": f"Bearer {run.run_token}", "idempotency-key": str(uuid.uuid4()), "content-type": "application/json"}


async def test_a_client_that_disconnects_mid_stream_stops_the_source_read_and_leaves_an_unknown_cancelled_call(
    stack, owner_sessionmaker
):
    app, gateway, upstream, run = stack
    reached = asyncio.Event()

    async def body():
        yield FIRST
        reached.set()
        await asyncio.sleep(3600)  # источник продолжает «генерировать»

    upstream.handler = lambda request: httpx.Response(200, headers=SSE_HEADERS, content=body())
    call = DisconnectingCall(app, "/v1/chat/completions", request_headers(run), chat_body(stream=True))

    await asyncio.wait_for(call.disconnected.wait(), 10)  # клиент получил первый кусок и ушёл
    await asyncio.wait_for(asyncio.shield(call.task), 10)  # приложение обязано заметить обрыв и завершиться
    await gateway.registry.wait_idle(10)

    assert call.status == 200 and call.body_chunks[0] == FIRST
    state = await snapshot(owner_sessionmaker)
    assert [o.state for o in state["operations"]] == ["unknown"]
    assert [r.state for r in state["reservations"]] == ["uncertain"]
    assert [e.outcome for e in state["events"]] == ["cancelled"]
    assert gateway.registry.pending_refs() == []


async def test_a_complete_stream_is_not_disturbed_by_the_disconnect_machinery(stack, owner_sessionmaker):
    app, gateway, upstream, run = stack
    stream = [sse_delta("при"), sse_usage(100, 20), DONE]
    upstream.handler = lambda request: httpx.Response(200, headers=SSE_HEADERS, content=b"".join(stream))
    call = DisconnectingCall(app, "/v1/chat/completions", request_headers(run), chat_body(stream=True), disconnect_after=999)
    await asyncio.wait_for(call.task, 10)
    await gateway.registry.wait_idle(5)
    assert b"".join(call.body_chunks) == b"".join(stream)
    state = await snapshot(owner_sessionmaker)
    assert [o.state for o in state["operations"]] == ["succeeded"] and [r.state for r in state["reservations"]] == ["settled"]
