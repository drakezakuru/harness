"""HTTP: поверхность моделей агента (/v1/*) — вход по run-токену, Idempotency-Key, конверт ошибок, потоки."""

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
    chat_body,
    completion,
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
STREAM = [sse_delta("при"), sse_delta("вет"), sse_usage(100, 20), DONE]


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


def headers(run, *, key: str | None = None, token: str | None = None) -> dict:
    return {
        "Authorization": f"Bearer {token or run.run_token}",
        "Idempotency-Key": key or str(uuid.uuid4()),
        "Content-Type": "application/json",
    }


def error_of(response, status, code: ErrorCode) -> dict:
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"schema_version", "error"} and body["error"]["code"] == code.value
    return body["error"]


async def test_a_completion_goes_through_with_the_run_token_and_a_key_and_returns_the_source_json(client, run, upstream):
    response = await client.post("/v1/chat/completions", content=chat_body(), headers=headers(run))
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["choices"][0]["message"]["content"] == "ответ"
    assert {"x-swarm-operation-id", "x-swarm-attempt-id", "x-correlation-id"} <= set(response.headers)
    assert len(response.headers.get_list("x-correlation-id")) == 1
    assert run.run_token not in repr(upstream.requests[0].headers)


async def test_a_stream_goes_through_as_event_stream_and_is_settled(client, run, upstream, owner_sessionmaker, gateway):
    upstream.handler = lambda request: httpx.Response(200, headers=SSE_HEADERS, content=b"".join(STREAM))
    response = await client.post("/v1/chat/completions", content=chat_body(stream=True), headers=headers(run))
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    assert response.content == b"".join(STREAM)
    await gateway.registry.wait_idle(5)
    state = await snapshot(owner_sessionmaker)
    assert [o.state for o in state["operations"]] == ["succeeded"] and [r.state for r in state["reservations"]] == ["settled"]


@pytest.mark.parametrize("key", [None, "", "not-a-uuid", "0" * 32, str(uuid.uuid4()) + "x"])
async def test_the_idempotency_key_is_required_and_must_be_a_canonical_uuid(client, run, upstream, key):
    request_headers = headers(run)
    if key is None:
        del request_headers["Idempotency-Key"]
    else:
        request_headers["Idempotency-Key"] = key
    response = await client.post("/v1/chat/completions", content=chat_body(), headers=request_headers)
    error = error_of(response, 422, ErrorCode.validation_error)
    assert error["field_errors"] == [{"field": "Idempotency-Key", "code": "uuid_required"}]
    assert upstream.sent == 0


async def test_the_same_key_is_not_paid_twice_over_http(client, run, upstream):
    key = str(uuid.uuid4())
    assert (await client.post("/v1/chat/completions", content=chat_body(), headers=headers(run, key=key))).status_code == 200
    again = await client.post("/v1/chat/completions", content=chat_body(), headers=headers(run, key=key))
    error_of(again, 409, ErrorCode.state_conflict)
    other = await client.post("/v1/chat/completions", content=chat_body(content="иначе"), headers=headers(run, key=key))
    error_of(other, 409, ErrorCode.idempotency_conflict)
    assert upstream.sent == 1


async def test_authentication_is_the_run_token_only(client, run, upstream):
    anonymous = {"Idempotency-Key": str(uuid.uuid4())}
    error_of(await client.post("/v1/chat/completions", content=chat_body(), headers=anonymous), 401, ErrorCode.unauthenticated)
    error_of(await client.get("/v1/models"), 401, ErrorCode.unauthenticated)
    wrong = headers(run, token="x" * 40)
    response = await client.post("/v1/chat/completions", content=chat_body(), headers=wrong)
    error_of(response, 409, ErrorCode.stale_run)  # чужой токен — не запущенный run, а не «неверный пароль»
    assert upstream.sent == 0


async def test_capabilities_of_the_run_decide_which_models_it_may_call_and_see(sessionmaker, client, upstream):
    free_only = await start_run(sessionmaker, capabilities=("llm.free",))
    error_of(
        await client.post("/v1/chat/completions", content=chat_body("paid-m"), headers=headers(free_only)),
        403, ErrorCode.forbidden,
    )
    ok = await client.post("/v1/chat/completions", content=chat_body("free-m"), headers=headers(free_only))
    assert ok.status_code == 200, ok.text
    listed = (await client.get("/v1/models", headers={"Authorization": f"Bearer {free_only.run_token}"})).json()
    assert listed["object"] == "list" and [m["id"] for m in listed["data"]] == ["free-m"]


async def test_the_model_list_for_a_paid_run_has_both_and_never_leaks_sources_or_prices(client, run):
    response = await client.get("/v1/models", headers={"Authorization": f"Bearer {run.run_token}"})
    assert response.status_code == 200
    data = response.json()["data"]
    assert [m["id"] for m in data] == ["free-m", "paid-m"]
    text = response.text
    assert "models.invalid" not in text and "up-paid-m" not in text and "usd" not in text.lower()


async def test_source_errors_use_the_closed_envelope_and_a_retry_after_header(client, run, upstream):
    upstream.handler = lambda request: httpx.Response(429, headers={"retry-after": "9"}, json={"error": "PROVIDER-DETAIL"})
    response = await client.post("/v1/chat/completions", content=chat_body(), headers=headers(run))
    error = error_of(response, 429, ErrorCode.rate_limited)
    assert response.headers["retry-after"] == "9" and error["retry_after_ms"] == 9000
    assert "PROVIDER-DETAIL" not in response.text and "models.invalid" not in response.text and error["operation_id"]


async def test_a_bad_request_is_refused_without_echoing_it_and_without_a_row(client, run, upstream, owner_sessionmaker):
    marker = "СЕКРЕТНЫЙ-МАРКЕР-98765"
    response = await client.post("/v1/chat/completions", content=chat_body(content=marker, temperature=9), headers=headers(run))
    error_of(response, 422, ErrorCode.validation_error)
    assert marker not in response.text
    unsupported = await client.post("/v1/chat/completions", content=chat_body(functions=[]), headers=headers(run))
    error_of(unsupported, 422, ErrorCode.unsupported_feature)
    notjson = await client.post("/v1/chat/completions", content=b"{oops", headers=headers(run))
    error_of(notjson, 422, ErrorCode.validation_error)
    assert upstream.sent == 0 and not (await snapshot(owner_sessionmaker))["operations"]


async def test_an_oversized_body_is_refused_before_it_is_read_in_full(client, run, upstream):
    big = chat_body(content="я" * (4 * 1024 * 1024 + 10))  # больше 8 MiB в UTF-8
    error_of(await client.post("/v1/chat/completions", content=big, headers=headers(run)), 413, ErrorCode.payload_too_large)
    assert upstream.sent == 0


async def test_without_a_gateway_the_surface_is_unavailable_not_a_crash(sessionmaker, run):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as bare:
        response = await bare.post("/v1/chat/completions", content=chat_body(), headers=headers(run))
        error_of(response, 503, ErrorCode.dependency_unavailable)
        listed = await bare.get("/v1/models", headers={"Authorization": f"Bearer {run.run_token}"})
        error_of(listed, 503, ErrorCode.dependency_unavailable)


async def test_a_completion_response_is_exactly_what_the_source_returned(client, run, upstream):
    reply = completion(5, 7)
    upstream.handler = lambda request: httpx.Response(200, json=reply)
    response = await client.post("/v1/chat/completions", content=chat_body(), headers=headers(run))
    assert json.loads(response.content) == reply


async def test_an_unknown_outcome_is_linked_to_its_operation_by_header_and_a_repeat_is_operation_unknown(
    client, run, upstream
):
    def silence(request):
        raise httpx.ReadTimeout("тишина")

    upstream.handler = silence
    key = str(uuid.uuid4())
    first = await client.post("/v1/chat/completions", content=chat_body(), headers=headers(run, key=key))
    error = error_of(first, 503, ErrorCode.dependency_unavailable)
    operation_id = first.headers["x-swarm-operation-id"]
    assert error["operation_id"] == operation_id

    again = await client.post("/v1/chat/completions", content=chat_body(), headers=headers(run, key=key))
    error_of(again, 409, ErrorCode.operation_unknown)
    assert again.headers["x-swarm-operation-id"] == operation_id
    assert upstream.sent == 1


async def test_a_stream_cut_off_by_the_source_ends_with_an_error_event_and_never_with_done(client, run, upstream):
    sent = b"".join(STREAM[:2])  # ни usage, ни [DONE]
    upstream.handler = lambda request: httpx.Response(200, headers=SSE_HEADERS, content=sent)
    response = await client.post("/v1/chat/completions", content=chat_body(stream=True), headers=headers(run))
    assert response.status_code == 200 and response.content.startswith(sent)
    event = json.loads(response.content[len(sent) :].removeprefix(b"data: "))["error"]
    assert event["code"] == "dependency_unavailable" and event["operation_id"] and b"[DONE]" not in response.content


async def test_a_free_call_with_an_unknown_outcome_is_repeated_as_a_new_attempt_but_a_paid_one_never_is(client, run, upstream):
    def silence(request):
        raise httpx.ReadTimeout("тишина")

    upstream.handler = silence
    key = str(uuid.uuid4())
    first = await client.post("/v1/chat/completions", content=chat_body("free-m"), headers=headers(run, key=key))
    error_of(first, 503, ErrorCode.dependency_unavailable)
    operation_id = first.headers["x-swarm-operation-id"]

    reply = completion(5, 7)
    upstream.handler = lambda request: httpx.Response(200, json=reply)  # источник ожил
    again = await client.post("/v1/chat/completions", content=chat_body("free-m"), headers=headers(run, key=key))
    assert again.status_code == 200 and json.loads(again.content) == reply  # бесплатное чтение повторяется (→ п. B33)
    assert again.headers["x-swarm-operation-id"] == operation_id  # та же операция, вторая попытка
    assert upstream.sent == 2
