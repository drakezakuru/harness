"""HTTP: Anthropic-вход `/v1/messages` проходит через тот же шлюз и учёт."""

import json
import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.gateway.models import StaticSources
from swarmdeck.gateway.relay import Gateway
from swarmdeck.testing.gateway import (
    DONE,
    SSE_HEADERS,
    Upstream,
    free_spec,
    paid_spec,
    snapshot,
    source_of,
    sse_delta,
    sse_usage,
)
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import ErrorCode

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=77)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
async def upstream():
    return Upstream()


@pytest.fixture
async def gateway(sessionmaker, upstream):
    gw = Gateway(sessionmaker, StaticSources(source_of(paid_spec(), free_spec())), transport=upstream.transport())
    yield gw
    await gw.registry.wait_idle(5)
    await gw.aclose()


@pytest.fixture
async def client(sessionmaker, gateway):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER), gateway=gateway)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
async def run(sessionmaker):
    return await start_run(sessionmaker, capabilities=("llm.paid",))


def headers(run, key=None):
    return {"Authorization": f"Bearer {run.run_token}", "Idempotency-Key": key or str(uuid.uuid4())}


def request(**over) -> bytes:
    data = {"model": "paid-m", "max_tokens": 64, "messages": [{"role": "user", "content": "привет"}], **over}
    return json.dumps(data, ensure_ascii=False).encode()


async def test_a_message_is_returned_in_anthropic_form_and_settled(client, run, upstream, owner_sessionmaker):
    response = await client.post("/v1/messages", content=request(system="будь краток"), headers=headers(run))
    assert response.status_code == 200, response.text
    msg = response.json()
    assert msg["type"] == "message" and msg["model"] == "paid-m"
    assert msg["content"] == [{"type": "text", "text": "ответ"}]
    assert msg["usage"] == {"input_tokens": 100, "output_tokens": 20}
    sent = json.loads(upstream.requests[0].content)
    assert sent["messages"][0] == {"role": "system", "content": "будь краток"} and sent["max_tokens"] <= 64
    assert run.run_token not in repr(upstream.requests[0].headers)
    state = await snapshot(owner_sessionmaker)
    assert [o.state for o in state["operations"]] == ["succeeded"]


async def test_a_stream_is_translated_to_messages_events(client, run, upstream, gateway):
    stream = [sse_delta("при"), sse_delta("вет"), sse_usage(100, 20), DONE]
    upstream.handler = lambda r: httpx.Response(200, headers=SSE_HEADERS, content=b"".join(stream))
    response = await client.post("/v1/messages", content=request(stream=True), headers=headers(run))
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    names = [line.removeprefix("event: ") for line in response.text.splitlines() if line.startswith("event: ")]
    assert names == [
        "message_start", "content_block_start", "content_block_delta", "content_block_delta",
        "content_block_stop", "message_delta", "message_stop",
    ]
    await gateway.registry.wait_idle(5)


async def test_the_idempotency_key_is_required_and_unsupported_fields_never_reach_the_source(client, run, upstream):
    no_key = headers(run)
    del no_key["Idempotency-Key"]
    response = await client.post("/v1/messages", content=request(), headers=no_key)
    assert response.status_code == 422
    response = await client.post("/v1/messages", content=request(tools=[]), headers=headers(run))
    assert response.status_code == 422 and response.json()["error"]["code"] == ErrorCode.unsupported_feature.value
    assert upstream.sent == 0


async def test_the_same_key_is_not_paid_twice(client, run, upstream):
    key = str(uuid.uuid4())
    assert (await client.post("/v1/messages", content=request(), headers=headers(run, key))).status_code == 200
    again = await client.post("/v1/messages", content=request(), headers=headers(run, key))
    assert again.status_code == 409
    assert upstream.sent == 1


async def test_a_missing_run_token_is_unauthenticated(client, upstream):
    response = await client.post("/v1/messages", content=request(), headers={"Idempotency-Key": str(uuid.uuid4())})
    assert response.status_code == 401 and upstream.sent == 0
