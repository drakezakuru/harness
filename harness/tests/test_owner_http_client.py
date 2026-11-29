"""Synthetic transport/loopback checks of the actual owner HTTP contract."""

from __future__ import annotations

import io
import http.client
import json
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.response import addinfourl

import pytest

from harness.owner_client import HttpSwarmdeckClient, OwnerClientError, UnsupportedOwnerOperation


NODE = "00000000-0000-0000-0000-000000000049"
TASK = "00000000-0000-0000-0000-000000000103"
OWNER = "00000000-0000-0000-0000-000000000047"
CID = "00000000-0000-0000-0000-000000000123"
SECRET = "synthetic-cookie-value"
CSRF = "synthetic-csrf-value"
PASSWORD = "synthetic-password-value"


def session_payload(csrf=CSRF):
    return {"schema_version": "0.2", "owner_id": OWNER, "csrf_token": csrf,
            "expires_at": "2026-10-23T00:30:00.000Z"}


def wire_error(code="forbidden", retryable=False):
    return {"schema_version": "0.2", "error": {
        "code": code, "retryable": retryable, "correlation_id": CID,
        "message": PASSWORD + SECRET + CSRF,
    }}


class SyntheticTransport(urllib.request.BaseHandler):
    """Exercises urllib's real CookieProcessor, error processor and redirect handler.

    Only the final HTTPS socket operation is replaced; no DNS or remote requests.
    """

    handler_order = 100

    def __init__(self, responder):
        self.responder = responder
        self.calls = []

    def https_open(self, request):
        self.calls.append(request)
        status, body, headers = self.responder(request)
        message = Message()
        for key, value in headers:
            message.add_header(key, value)
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        response = addinfourl(io.BytesIO(raw), message, request.full_url, status)
        response.msg = "Synthetic"
        return response


def make_client(responder):
    client = HttpSwarmdeckClient("https://owner.invalid")
    transport = SyntheticTransport(responder)
    client._opener.add_handler(transport)
    return client, transport


def auth_responder(request):
    path = request.selector
    if path in ("/api/auth/login", "/api/auth/telegram"):
        return 200, session_payload(), [("Set-Cookie", f"swarm_session={SECRET}; Secure; HttpOnly; Path=/; SameSite=lax")]
    if path == "/api/auth/session":
        if request.get_header("Cookie") != f"swarm_session={SECRET}":
            return 401, wire_error("unauthenticated"), []
        return 200, session_payload(), []
    if path in ("/api/auth/logout", "/api/auth/logout-all"):
        assert request.get_header("Cookie") == f"swarm_session={SECRET}"
        assert request.get_header("X-csrf-token") == CSRF
        assert request.data is None
        return 204, b"not JSON and must not be parsed", [("Set-Cookie", "swarm_session=; Max-Age=0; Path=/")]
    raise AssertionError(path)


@pytest.mark.parametrize("logout", ["logout", "logout_all"])
def test_login_session_csrf_and_logout_204(logout):
    client, transport = make_client(auth_responder)
    public = client.login(PASSWORD, remember=True)
    assert public == {key: value for key, value in session_payload().items() if key != "csrf_token"}
    assert not client.requires_login
    login = transport.calls[0]
    assert json.loads(login.data) == {"password": PASSWORD, "remember": True}
    assert login.get_header("Authorization") is None
    assert login.get_header("X-csrf-token") is None
    assert client.session() == public
    assert transport.calls[-1].get_header("X-csrf-token") is None
    assert getattr(client, logout)() == {}
    assert client.requires_login and client._csrf is None and not list(client._cookies)
    with pytest.raises(OwnerClientError) as error:
        client.session()
    assert error.value.status == 401 and error.value.login_required


def test_telegram_submits_existing_widget_schema():
    client, transport = make_client(auth_responder)
    widget = {"id": "123", "auth_date": "1792665600", "hash": "synthetic-signature"}
    client.login_telegram(widget)
    assert transport.calls[-1].selector == "/api/auth/telegram"
    assert json.loads(transport.calls[-1].data) == {"data": widget, "remember": False}
    client.session()


def test_cookie_isolation_relogin_and_context_close():
    first, one = make_client(auth_responder)
    second, two = make_client(auth_responder)
    first.login(PASSWORD)
    with pytest.raises(OwnerClientError):
        second.session()
    assert two.calls[-1].get_header("Cookie") is None
    with first:
        first.login(PASSWORD)
        assert one.calls[-1].get_header("Cookie") is None  # prior login discarded
        first.session()
    assert first.requires_login and not list(first._cookies)
    assert SECRET not in repr(first) and CSRF not in repr(first)


def test_node_exact_path_and_preserve_nulls_measured_at_without_readiness():
    node = {"node_id": NODE, "fingerprint": None, "last_seen_at": None,
            "metrics": {"load1": None, "ram_free_mb": None, "measured_at": "2026-10-01T00:00:00Z"}}

    def respond(request):
        if request.selector.startswith("/api/auth/"):
            return auth_responder(request)
        assert request.method == "GET" and request.selector == f"/api/roy/nodes/{NODE}"
        assert request.get_header("Cookie") == f"swarm_session={SECRET}"
        assert request.get_header("X-csrf-token") is None
        return 200, {"schema_version": "0.2", "node": node}, []

    client, _ = make_client(respond)
    client.login(PASSWORD)
    assert client.server_status(NODE) == node
    assert "ready" not in client.server_status(NODE)


@pytest.mark.parametrize("kind", ["steer", "goal"])
@pytest.mark.parametrize("extras", [{}, {"accepted_at": "2026-10-22T00:30:00Z"}])
def test_steer_exact_uuid_body_no_text_rewrite_and_acceptance_only(kind, extras):
    receipt = {"override_id": CID, "kind": kind, "pending": True, **extras}

    def respond(request):
        if request.selector.startswith("/api/auth/"):
            return auth_responder(request)
        assert request.selector == f"/api/v1/royal/tasks/{TASK}/steer"
        assert request.method == "POST"
        assert request.get_header("X-csrf-token") == CSRF
        assert request.get_header("Cookie") == f"swarm_session={SECRET}"
        assert json.loads(request.data) == {"text": text, "kind": kind}
        return 200, receipt, []

    text = "Сначала исправь тест; synthetic api_key=example"
    client, transport = make_client(respond)
    client.login(PASSWORD)
    assert client.steer(TASK, text, kind=kind) == receipt
    assert len(transport.calls) == 2


def test_compatible_root_steer_and_missing_child_mapping():
    receipt = {"override_id": CID, "kind": "steer", "pending": True}
    client, transport = make_client(lambda req: (200, receipt, []))
    client._csrf = CSRF
    assert client.steer_agent(TASK, "root", "hello") == receipt
    assert json.loads(transport.calls[-1].data) == {"text": "hello", "kind": "steer"}
    with pytest.raises(ValueError, match="child label"):
        client.steer_agent(TASK, "root.1", "hello")
    assert len(transport.calls) == 1


@pytest.mark.parametrize("operation", ["worker_control", "run_check_preset", "clean_staging"])
def test_operations_without_server_capability_are_unsupported_and_send_no_command(operation):
    """Capability absent (older server: 404 on the probe) -> unsupported; the only request is the GET probe, never a POST."""
    def responder(request):
        if request.selector == f"/api/harness/servers/{NODE}/operations":
            return 404, wire_error("not_found"), []
        return auth_responder(request)

    client, transport = make_client(responder)
    args = (NODE, "restart") if operation == "worker_control" else (NODE, "pytest")
    if operation == "clean_staging":
        args = (NODE,)
    with pytest.raises(UnsupportedOwnerOperation):
        getattr(client, operation)(*args)
    assert [r.get_method() for r in transport.calls if "/api/harness/" in r.selector] == ["GET"]


def test_401_preserves_envelope_and_requires_new_login_without_retry():
    client, transport = make_client(lambda req: (401, wire_error("unauthenticated"), []))
    client._csrf = CSRF
    with pytest.raises(OwnerClientError) as caught:
        client.steer(TASK, "hello")
    error = caught.value
    assert (error.status, error.code, error.retryable, error.correlation_id) == (401, "unauthenticated", False, CID)
    assert error.login_required and client.requires_login and client._csrf is None
    assert not error.outcome_unknown
    assert len(transport.calls) == 1
    assert all(secret not in str(error) + repr(error) for secret in (PASSWORD, SECRET, CSRF))


@pytest.mark.parametrize("refresh_status", [200, 401, 503])
def test_403_refreshes_session_but_never_retries_mutation(refresh_status):
    def respond(request):
        if request.method == "POST":
            return 403, wire_error(), []
        assert request.selector == "/api/auth/session"
        return (200, session_payload("fresh-csrf"), []) if refresh_status == 200 else (refresh_status, wire_error(), [])

    client, transport = make_client(respond)
    client._csrf = CSRF
    with pytest.raises(OwnerClientError) as error:
        client.steer(TASK, "hello")
    assert error.value.status == 403 and error.value.code == "forbidden" and error.value.correlation_id == CID
    assert not error.value.outcome_unknown
    assert [r.method for r in transport.calls] == ["POST", "GET"]
    assert client._csrf == ("fresh-csrf" if refresh_status == 200 else None)
    if refresh_status == 401:
        assert client.requires_login


def test_missing_csrf_reads_session_before_post():
    def respond(request):
        if request.method == "GET":
            return 200, session_payload(), []
        assert request.get_header("X-csrf-token") == CSRF
        return 200, {"override_id": CID, "kind": "steer", "pending": True}, []

    client, transport = make_client(respond)
    client.steer(TASK, "hello")
    assert [r.method for r in transport.calls] == ["GET", "POST"]


def test_cookie_renewal_and_expired_cookie_follow_jar_semantics():
    count = 0

    def respond(request):
        nonlocal count
        count += 1
        if count == 1:
            return auth_responder(request)
        if count == 2:
            assert request.get_header("Cookie") == f"swarm_session={SECRET}"
            return 200, session_payload("renewed-csrf"), [("Set-Cookie", "swarm_session=renewed-cookie; Secure; Path=/")]
        assert request.get_header("Cookie") == "swarm_session=renewed-cookie"
        return 200, session_payload("renewed-csrf"), []

    client, transport = make_client(respond)
    client.login(PASSWORD, remember=True)
    client.session()
    client.session()
    assert client._csrf == "renewed-csrf"
    for cookie in client._cookies:
        cookie.expires = 1
    transport.responder = lambda request: (401, wire_error("unauthenticated"), [])
    with pytest.raises(OwnerClientError):
        client.session()
    assert transport.calls[-1].get_header("Cookie") is None
    assert client.requires_login and not list(client._cookies)


def test_retryable_wire_error_does_not_retry_post():
    client, transport = make_client(lambda req: (503, wire_error("dependency_unavailable", True), []))
    client._csrf = CSRF
    with pytest.raises(OwnerClientError) as caught:
        client.steer(TASK, "hello")
    assert caught.value.retryable is True
    assert caught.value.correlation_id == CID
    assert caught.value.outcome_unknown
    assert len(transport.calls) == 1


@pytest.mark.parametrize("status", [500, 502, 503, 504])
@pytest.mark.parametrize("mutation", [False, True])
def test_gateway_response_is_unknown_only_for_mutation_without_retry(status, mutation):
    body = f"<html>proxy error {PASSWORD} {SECRET} {CSRF}</html>".encode()
    client, transport = make_client(lambda req: (status, body, [("Content-Type", "text/html")]))
    client._csrf = CSRF
    with pytest.raises(OwnerClientError) as caught:
        client.steer(TASK, "hello") if mutation else client.server_status(NODE)
    error = caught.value
    assert error.status == status and error.code == "http_error"
    assert error.outcome_unknown is mutation
    assert not error.retryable
    assert [r.method for r in transport.calls] == ["POST" if mutation else "GET"]
    assert all(secret not in str(error) + repr(error) for secret in (PASSWORD, SECRET, CSRF))


@pytest.mark.parametrize("status,body,unknown", [
    (502, wire_error("dependency_unavailable", True), True),
    (504, {"error": "proxy error"}, True),
    (400, {}, True),
    (400, {"error": {"code": "validation_error"}}, True),
    (400, {"schema_version": "0.2", "error": {"code": ""}}, True),
    (400, wire_error("validation_error"), False),
    (404, wire_error("not_found"), False),
    (409, wire_error("state_conflict"), False),
    (429, wire_error("rate_limited", True), False),
])
def test_mutation_error_needs_authoritative_refusal(status, body, unknown):
    client, transport = make_client(lambda req: (status, body, []))
    client._csrf = CSRF
    with pytest.raises(OwnerClientError) as caught:
        client.steer(TASK, "hello")
    assert caught.value.status == status
    assert caught.value.outcome_unknown is unknown
    assert [r.method for r in transport.calls] == ["POST"]


@pytest.mark.parametrize("status,body", [
    (200, {}),
    (200, {"error": "proxy error"}),
    (200, {"message": PASSWORD + SECRET + CSRF}),
    (204, b""),
    (200, {"pending": True}),
    (200, {"kind": "steer", "pending": True}),
    (200, {"override_id": CID, "pending": True}),
    (200, {"override_id": CID, "kind": "steer"}),
    *[(200, {"override_id": value, "kind": "steer", "pending": True})
      for value in (None, "", "not-a-uuid", 123, [], {})],
    *[(200, {"override_id": CID, "kind": value, "pending": True})
      for value in (None, "goal", "unknown", 1, [])],
    *[(200, {"override_id": CID, "kind": "steer", "pending": value})
      for value in (False, None, 1, "true")],
])
def test_invalid_steer_receipt_is_safe_unknown_without_retry(status, body):
    client, transport = make_client(lambda req: (status, body, []))
    client._csrf = CSRF
    with pytest.raises(OwnerClientError) as caught:
        client.steer(TASK, "hello")
    error = caught.value
    assert error.code == "invalid_steer_receipt" and error.outcome_unknown
    assert not error.retryable and not error.login_required
    assert error.__suppress_context__
    assert all(secret not in str(error) + repr(error) for secret in (PASSWORD, SECRET, CSRF))
    assert [r.method for r in transport.calls] == ["POST"]


@pytest.mark.parametrize("body", [b'{"override_id":', b"[]", b"null", b"<html>proxy error</html>"])
def test_malformed_steer_json_is_unknown_without_retry(body):
    client, transport = make_client(lambda req: (200, body, []))
    client._csrf = CSRF
    with pytest.raises(OwnerClientError) as caught:
        client.steer(TASK, "hello")
    assert caught.value.code == "invalid_response" and caught.value.outcome_unknown
    assert not caught.value.retryable
    assert [r.method for r in transport.calls] == ["POST"]


def test_failed_login_forgets_previous_session_and_does_not_refresh_403():
    client, transport = make_client(auth_responder)
    client.login(PASSWORD)
    transport.responder = lambda req: (403, wire_error(), [])
    with pytest.raises(OwnerClientError):
        client.login(PASSWORD)
    assert len(transport.calls) == 2
    assert client.requires_login and client._csrf is None and not list(client._cookies)


def test_partial_response_body_is_unknown_for_post_without_retry():
    class BrokenBody(io.BytesIO):
        def read(self, *args):
            raise http.client.IncompleteRead(b"partial")

    class BrokenTransport(urllib.request.BaseHandler):
        def https_open(self, request):
            response = addinfourl(BrokenBody(), Message(), request.full_url, 200)
            response.msg = "Synthetic"
            return response

    client = HttpSwarmdeckClient("https://owner.invalid")
    client._opener.add_handler(BrokenTransport())
    client._csrf = CSRF
    with pytest.raises(OwnerClientError) as caught:
        client.steer(TASK, "hello")
    assert caught.value.outcome_unknown and caught.value.code == "network_error"


@pytest.mark.parametrize("status,body,code", [
    (200, b"<html>proxy page</html>", "invalid_response"),
    (200, b"[]", "invalid_response"),
    (502, b"<html>proxy page</html>", "http_error"),
    (401, b"not json", "http_error"),
    (429, wire_error("rate_limited", True), "rate_limited"),
])
def test_non_json_and_error_envelopes(status, body, code):
    client, transport = make_client(lambda req: (status, body, []))
    with pytest.raises(OwnerClientError) as caught:
        client.server_status(NODE)
    assert caught.value.status == status and caught.value.code == code
    assert caught.value.retryable is (status == 429)
    assert caught.value.login_required is (status == 401)
    assert len(transport.calls) == 1


@pytest.mark.parametrize("network_failure", [TimeoutError(PASSWORD), urllib.error.URLError(SECRET), ConnectionResetError(CSRF)])
@pytest.mark.parametrize("mutation", [False, True])
def test_network_errors_no_post_retry_no_secret_echo(network_failure, mutation):
    def fail(request):
        raise network_failure

    client, transport = make_client(fail)
    client._csrf = CSRF
    with pytest.raises(OwnerClientError) as caught:
        client.steer(TASK, "hello") if mutation else client.server_status(NODE)
    error = caught.value
    assert error.status is None and error.code == "network_error"
    assert error.outcome_unknown is mutation and error.retryable is not mutation
    assert all(secret not in str(error) + repr(error) for secret in (PASSWORD, SECRET, CSRF))
    assert error.__suppress_context__
    assert len(transport.calls) == 1


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_not_followed_even_on_post_or_same_host_other_origin(status):
    client, transport = make_client(lambda req: (status, b"", [("Location", "https://owner.invalid:8443/stolen")]))
    client._csrf = CSRF
    with pytest.raises(OwnerClientError) as error:
        client.steer(TASK, "hello")
    assert error.value.status == status and len(transport.calls) == 1


@contextmanager
def loopback_server(responder):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            status, headers, body = responder(self)
            self.send_response(status)
            for key, value in headers:
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_secure_cookie_is_not_sent_over_explicit_test_loopback_http():
    received = []

    def respond(request):
        received.append(request.headers.get("Cookie"))
        return 200, [("Set-Cookie", f"swarm_session={SECRET}; Secure; HttpOnly; Path=/")], json.dumps(session_payload()).encode()

    with loopback_server(respond) as origin:
        client = HttpSwarmdeckClient(origin, allow_loopback_http_for_tests=True)
        client.session()
        assert any(cookie.secure and cookie.name == "swarm_session" for cookie in client._cookies)
        client.session()
    assert received == [None, None]


def test_real_loopback_cross_origin_redirect_never_contacts_destination():
    destination_calls = []
    with loopback_server(lambda request: (destination_calls.append(request.path) or 200, [], b"{}")) as dest:
        with loopback_server(lambda request: (302, [("Location", dest + "/stolen")], b"")) as origin:
            client = HttpSwarmdeckClient(origin, allow_loopback_http_for_tests=True)
            with pytest.raises(OwnerClientError) as error:
                client.server_status(NODE)
            assert error.value.status == 302
    assert not destination_calls


@pytest.mark.parametrize("origin", [
    "http://127.0.0.1:8000", "http://example.invalid", "https://user:pass@example.invalid",
    "https://example.invalid/path", "https://example.invalid?secret=x", "https://example.invalid#fragment",
    "https://example.invalid:bad", "https://example.invalid:0", "https://example.invalid\n",
])
def test_invalid_or_insecure_origin(origin):
    with pytest.raises(ValueError):
        HttpSwarmdeckClient(origin)


@pytest.mark.parametrize("origin", ["http://example.invalid", "http://localhost", "http://127.0.0.1.example.invalid"])
def test_http_test_switch_requires_literal_loopback(origin):
    with pytest.raises(ValueError):
        HttpSwarmdeckClient(origin, allow_loopback_http_for_tests=True)


def test_default_https_bearer_incompatibility_and_compatible_reexports():
    from harness.tui import HttpSwarmdeckClient as Reexport, SwarmdeckClient
    from harness.owner_client import SwarmdeckClient as OriginalProtocol

    assert HttpSwarmdeckClient().api_base.startswith("https://")
    assert Reexport is HttpSwarmdeckClient and SwarmdeckClient is OriginalProtocol
    with pytest.raises(ValueError, match="incompatible") as error:
        HttpSwarmdeckClient(token=SECRET)
    assert SECRET not in str(error.value)


@pytest.mark.parametrize("operation", [
    lambda c: c.server_status("srv-1"), lambda c: c.steer("root.1", "hello"),
    lambda c: c.steer(TASK, ""), lambda c: c.steer(TASK, " " * 3),
    lambda c: c.steer(TASK, "x" * 4001), lambda c: c.steer(TASK, "hello", kind="unknown"),
])
def test_invalid_target_or_steer_never_calls_network(operation):
    client, transport = make_client(auth_responder)
    with pytest.raises(ValueError):
        operation(client)
    assert not transport.calls


@pytest.mark.parametrize("payload,method", [
    ({"schema_version": "0.2", "csrf_token": CSRF}, "login"),
    ({"schema_version": "0.1", **{k: v for k, v in session_payload().items() if k != "schema_version"}}, "session"),
    ({"schema_version": "0.2", "node": None}, "server_status"),
])
def test_malformed_session_or_node_response(payload, method):
    client, _ = make_client(lambda req: (200, payload, []))
    with pytest.raises(OwnerClientError):
        getattr(client, method)(*(() if method == "session" else (NODE if method == "server_status" else PASSWORD,)))
    if method != "server_status":
        assert client.requires_login and client._csrf is None
