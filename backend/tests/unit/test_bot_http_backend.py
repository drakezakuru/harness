"""HttpBackend бота: какой запрос уходит в API (метод, путь, тело) и как разбирается ответ; отказы становятся BackendError."""

import json
import uuid

import httpx
import pytest

from swarmdeck.bot.backend import BackendError, HttpBackend

ID, CMD = uuid.UUID(int=1), uuid.UUID(int=2)
ENVELOPE = {"schema_version": "0.2", "command_id": str(CMD)}


class Recorder:
    def __init__(self, body):
        self.body, self.requests = body, []

    def __call__(self, request):
        self.requests.append(request)
        return httpx.Response(200, json=self.body)


def backend(body):
    recorder = Recorder(body)
    return HttpBackend(httpx.AsyncClient(transport=httpx.MockTransport(recorder), base_url="http://t")), recorder


def sent(recorder):
    request = recorder.requests[-1]
    return request.method, request.url.path, dict(request.url.params), json.loads(request.content) if request.content else None


CASES = [
    ("telegram", (), {}, {"data": "T"}, "T", ("GET", "/api/telegram", {}, None)),
    ("telegram_action", ("queue/1/cancel", {"x": 1}), {}, {"data": "T"}, "T", ("POST", "/api/telegram/queue/1/cancel", {}, {"x": 1})),
    ("system", (), {}, {"data": "S"}, "S", ("GET", "/api/system", {}, None)),
    ("task", (ID,), {}, {"data": "K"}, "K", ("GET", f"/api/tasks/{ID}", {}, None)),
    ("task_result", (ID,), {}, {"data": "R"}, "R", ("GET", f"/api/tasks/{ID}/result", {}, None)),
    ("task_question", (ID,), {}, {"data": "Q"}, "Q", ("GET", f"/api/tasks/{ID}/question", {}, None)),
    ("tasks", (5,), {}, {"items": [1]}, [1], ("GET", "/api/tasks", {"limit": "5"}, None)),
    ("profiles", (), {}, {"items": [2]}, [2], ("GET", "/api/profiles", {}, None)),
    ("jobs", (), {}, {"items": [3]}, [3], ("GET", "/api/jobs", {}, None)),
    ("setup", (), {}, {"items": [4]}, [4], ("GET", "/api/setup", {}, None)),
    ("findings", ("new", 7), {}, {"items": [5]}, [5], ("GET", "/api/findings", {"limit": "7", "status": "new"}, None)),
    ("findings", (None, 7), {}, {"items": [5]}, [5], ("GET", "/api/findings", {"limit": "7"}, None)),
    ("finding", (ID,), {}, {"data": "F"}, "F", ("GET", f"/api/findings/{ID}", {}, None)),
    ("credentials", (), {}, {"data": {"items": [6]}}, [6], ("GET", "/api/credentials", {}, None)),
    ("sources", (), {}, {"data": {"items": [7]}}, [7], ("GET", "/api/sources", {}, None)),
    ("bridge_urls", (), {}, {"data": {"items": ["u"]}}, ["u"], ("GET", "/api/bridge-urls", {}, None)),
    ("notifications", (), {}, {"data": "N"}, "N", ("GET", "/api/settings/notifications", {}, None)),
    ("services", (), {}, {"items": [8]}, {"items": [8]}, ("GET", "/api/services", {}, None)),
    ("usage", ("7d",), {}, {"u": 1}, {"u": 1}, ("GET", "/api/usage", {"range": "7d", "bucket": "day"}, None)),
    ("budget", (), {}, {"b": 1}, {"b": 1}, ("GET", "/api/budget", {}, None)),
    ("claim_trust", (), {}, {"mode": "auto"}, {"mode": "auto"}, ("GET", "/api/settings/claim-trust", {}, None)),
    ("verify_requests", (), {}, {"items": [9]}, [9], ("GET", "/api/verify/requests", {}, None)),
    ("patches", (), {}, {"items": [10]}, [10], ("GET", "/api/patches", {}, None)),
    ("patch", (ID,), {}, {"data": "P"}, "P", ("GET", f"/api/patches/{ID}", {}, None)),
    ("source_check", (ID,), {}, {"data": "C"}, "C", ("POST", f"/api/sources/{ID}/check", {}, None)),
    ("sessions", (5,), {}, {"sessions": [{"session_id": "s"}]}, [{"session_id": "s"}],
     ("GET", "/api/v1/royal/sessions", {"limit": "5", "archive": "active"}, None)),
    ("session_messages", (ID, 8), {}, {"messages": [{"id": 1}], "more": False}, {"messages": [{"id": 1}], "more": False},
     ("GET", f"/api/v1/royal/sessions/{ID}/messages", {"limit": "8"}, None)),
    ("current_session", (), {}, {"session_id": None}, None, ("GET", "/api/owner/current-session", {}, None)),
    ("approvals", ("pending", 5), {}, {"items": [{"approval_id": "a"}]}, [{"approval_id": "a"}],
     ("GET", "/api/approvals", {"status": "pending", "limit": "5"}, None)),
]


@pytest.mark.parametrize(("method", "args", "kwargs", "body", "expected", "request_shape"), CASES, ids=[c[0] + str(i) for i, c in enumerate(CASES)])
async def test_reads_use_the_documented_endpoint_and_unwrap_the_answer(method, args, kwargs, body, expected, request_shape):
    http, recorder = backend(body)
    assert await getattr(http, method)(*args, **kwargs) == expected
    assert sent(recorder) == request_shape


MUTATIONS = [
    ("create_task", ("цель", CMD), {"role": "researcher", "important": True}, "POST", "/api/tasks", None,
     {"goal": "цель", "role": "researcher", "important": True, "input_artifact_ids": [], "template_id": None, "template_revision": None}),
    ("task_action", (ID, "pause"), {"revision": "3", "command_id": CMD}, "POST", f"/api/tasks/{ID}/pause", "3", {}),
    ("profile_run", (ID,), {"revision": "2", "command_id": CMD}, "POST", f"/api/profiles/{ID}/run", "2", {}),
    ("official_domain_add", ("openai.com", CMD), {}, "POST", "/api/official-domains", None, {"domain": "openai.com", "official": True}),
    ("notifications_patch", (), {"values": {"digest_enabled": True}, "revision": "4", "command_id": CMD}, "PATCH", "/api/settings/notifications", "4", {"digest_enabled": True}),
    ("budget_patch", (), {"limit_usd": "25", "enabled": True, "revision": "5", "command_id": CMD}, "PATCH", "/api/budget/paid_global", "5", {"limit_usd": "25", "enabled": True}),
    ("claim_trust_patch", (), {"mode": "confirm", "revision": "6", "command_id": CMD}, "PATCH", "/api/settings/claim-trust", "6", {"mode": "confirm"}),
    ("finding_patch", (ID,), {"revision": "7", "command_id": CMD, "payload": {"status": "taken"}}, "PATCH", f"/api/findings/{ID}", "7", {"status": "taken"}),
    ("stop", (CMD,), {}, "POST", "/api/system/stop", None, {}),
    ("resume", ("barrier-1",), {"revision": "8", "command_id": CMD}, "POST", "/api/system/resume", "8", {"barrier_id": "barrier-1"}),
    ("patch_decide", (ID,), {"accept": True, "revision": "9", "command_id": CMD}, "POST", f"/api/patches/{ID}/decision", "9", {"decision": "accept"}),
    ("patch_decide", (ID,), {"accept": False, "revision": "9", "command_id": CMD}, "POST", f"/api/patches/{ID}/decision", "9", {"decision": "reject"}),
    ("approval_decide", (ID,), {"decision": "approve", "revision": "4", "command_id": CMD}, "POST", f"/api/approvals/{ID}/decision", "4", {"decision": "approve"}),
    ("approval_decide", (ID,), {"decision": "reject", "revision": "4", "command_id": CMD}, "POST", f"/api/approvals/{ID}/decision", "4", {"decision": "reject"}),
]


async def test_session_send_and_selection_use_their_own_bodies():
    """Чат-команда идёт без C0-конверта (endpoint ждёт command_id+text), выбор — плоским телом."""
    http, recorder = backend({"state": "dispatched"})
    assert await http.session_send(ID, "привет", CMD) == {"state": "dispatched"}
    assert sent(recorder) == ("POST", f"/api/v1/royal/sessions/{ID}/commands", {}, {"command_id": str(CMD), "text": "привет"})

    http, recorder = backend({"session_id": str(ID)})
    assert await http.set_current_session(ID) == ID
    assert sent(recorder) == ("PUT", "/api/owner/current-session", {}, {"session_id": str(ID)})

    http, recorder = backend({"session_id": None})
    assert await http.set_current_session(None) is None
    assert sent(recorder)[3] == {"session_id": None}


@pytest.mark.parametrize(("method", "args", "kwargs", "http_method", "path", "revision", "payload"), MUTATIONS, ids=[f"{m[0]}-{i}" for i, m in enumerate(MUTATIONS)])
async def test_commands_carry_the_envelope_with_the_expected_revision_and_unwrap_the_result(method, args, kwargs, http_method, path, revision, payload):
    http, recorder = backend({"result": {"ok": method}})
    assert await getattr(http, method)(*args, **kwargs) == {"ok": method}
    verb, url, _, body = sent(recorder)
    assert (verb, url) == (http_method, path)
    assert body == {**ENVELOPE, "expected_revision": revision, "payload": payload}


async def test_key_and_source_creation_send_the_fields_the_api_requires_and_unwrap_data():
    http, recorder = backend({"data": {"id": "x"}})
    await http.create_credential(provider="bridge", label="мост", secret="placeholder", endpoint_policy_id=ID, command_id=CMD)
    assert sent(recorder)[:2] == ("POST", "/api/credentials")
    assert sent(recorder)[3] | {"secret": "…"} == {**ENVELOPE, "expected_revision": None, "provider": "bridge", "kind": "bridge", "zone": "owner",
                                                    "endpoint_policy_id": str(ID), "secret": "…", "label": "мост"}
    assert await http.create_source(credential_id=ID, base_url="http://127.0.0.1:12007/v1", endpoint_policy_id=ID, aliases=["fast"]) == {"id": "x"}
    body = sent(recorder)[3]
    assert body["kind"] == "bridge" and body["model_aliases"] == ["fast"] and body["endpoint_policy_id"] == str(ID) and body["capabilities"] == ["llm.free"]
    for method, enabled in (("source_enable", True), ("credential_enable", False)):
        await getattr(http, method)(ID, revision="3", enabled=enabled)
        assert sent(recorder)[3] == {"schema_version": "0.2", "expected_revision": "3", "manual_enabled": enabled}


@pytest.mark.parametrize(
    ("status", "body", "code"),
    [(409, {"error": {"code": "stale_revision"}}, "stale_revision"), (403, {"error": {"code": "forbidden"}}, "forbidden"),
     (502, "not json", "dependency_unavailable"), (500, {"detail": "x"}, "dependency_unavailable"), (404, [], "dependency_unavailable")],
)
async def test_an_error_answer_becomes_a_backend_error_with_the_wire_code_or_a_safe_default(status, body, code):
    def handler(request):
        return httpx.Response(status, json=body) if not isinstance(body, str) else httpx.Response(status, text=body)

    http = HttpBackend(httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://t"))
    with pytest.raises(BackendError) as error:
        await http.system()
    assert error.value.code == code and error.value.status == status
