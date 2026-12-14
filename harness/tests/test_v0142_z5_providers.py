"""Wave 1 Zone Z5-PROVIDERS tests for Sqwidix 0.1.4.2 (H08-S05-04, H08-S08-12, H08-S09-05)."""

from __future__ import annotations

import http.server
import json
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from sqwidix.config import (
    ConfigError,
    ModelConfig,
    SecretResolverCache,
    clear_secret_cache,
    format_env_secret_ref,
    is_cmd_secret_ref,
    is_env_secret_ref,
    parse,
    parse_cmd_secret_ref,
    parse_env_secret_ref,
    resolve_secret_ref,
)
from sqwidix.config_dump import config_to_dict, dump_toml
from sqwidix.diagnostics import (
    build_doctor_endpoints_section,
    check_endpoint_reachability,
)
from sqwidix.llm_profiles import (
    RouteValidationRateLimiter,
    format_profile_secret_ref,
    validate_route_on_save,
)
from sqwidix.model import (
    FallbackModel,
    HttpModel,
    ModelReply,
    ModelUnavailable,
    StreamStartBuffer,
    build_host_transport_headers,
    strip_gateway_headers_from_env,
    validate_gateway_headers,
)
from sqwidix.model_orchestrator import (
    AUTH_COOLDOWN_S,
    RATE_LIMIT_COOLDOWN_S,
    CooldownKind,
    FailoverCandidate,
    FailoverOrchestrator,
    ProviderCooldownTracker,
    seconds_until_next_utc_midnight,
)


def _synth_key(suffix: str = "provider-key-0142") -> str:
    return "sk-" + suffix


# ---------------------------------------------------------------------------
# H08-S05-04: env:VAR_NAME references & !command secret resolvers + memory cache
# ---------------------------------------------------------------------------


def test_env_secret_ref_stores_only_var_name_and_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = _synth_key("env-secret-9999")
    monkeypatch.setenv("MY_PROVIDER_TOKEN", secret + "\n")

    ref = format_env_secret_ref("MY_PROVIDER_TOKEN")
    assert ref == "env:MY_PROVIDER_TOKEN"
    assert is_env_secret_ref(ref)
    assert parse_env_secret_ref(ref) == "MY_PROVIDER_TOKEN"
    assert format_profile_secret_ref(None, env_var="MY_PROVIDER_TOKEN") == "env:MY_PROVIDER_TOKEN"

    cfg = parse({
        "model": {"base_url": "http://127.0.0.1:9/v1", "model": "m", "key_file": ref},
        "profiles": {"alt": {"base_url": "http://127.0.0.1:9/v1", "model": "m2", "key_file": ref}},
    })
    dumped = dump_toml(cfg)
    assert "env:MY_PROVIDER_TOKEN" in dumped
    assert secret not in dumped
    assert parse(config_to_dict(cfg)).model.key_file == "env:MY_PROVIDER_TOKEN"

    resolved = resolve_secret_ref(ref)
    assert resolved == secret


def test_env_secret_ref_validation_and_missing_errors() -> None:
    with pytest.raises(ConfigError):
        format_env_secret_ref("123BAD")
    with pytest.raises(ConfigError):
        parse_env_secret_ref("env:")
    with pytest.raises(ConfigError):
        parse_env_secret_ref("env:BAD=VALUE")
    with pytest.raises(ConfigError):
        parse({"model": {"base_url": "http://127.0.0.1:9/v1", "model": "m", "key_file": "env:bad name"}})
    with pytest.raises(ConfigError, match="MISSING_TEST_VAR_XYZ"):
        resolve_secret_ref("env:MISSING_TEST_VAR_XYZ", environ={})
    with pytest.raises(ConfigError, match="пуста"):
        resolve_secret_ref("env:EMPTY_VAR", environ={"EMPTY_VAR": "   \n"})


def test_cmd_secret_resolver_argv_strips_newline_and_caches_in_memory() -> None:
    clear_secret_cache()
    calls: list[list[str]] = []
    secret = _synth_key("cmd-secret-4242")

    def fake_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs.get("shell") is False
        assert kwargs.get("timeout") == 3.0
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout=secret + "\r\n", stderr="")

    now = [100.0]
    cache = SecretResolverCache(ttl_s=60.0, clock=lambda: now[0])
    ref = "!secret-tool lookup service sqwidix"
    assert is_cmd_secret_ref(ref)
    assert parse_cmd_secret_ref(ref) == ("secret-tool", "lookup", "service", "sqwidix")

    v1 = resolve_secret_ref(ref, cache=cache, timeout_s=3.0, runner=fake_runner)
    v2 = resolve_secret_ref(ref, cache=cache, timeout_s=3.0, runner=fake_runner)
    assert v1 == secret
    assert v2 == secret
    assert len(calls) == 1
    assert secret not in repr(cache)
    assert "entries=1" in repr(cache)

    # After TTL expires, resolver runs again
    now[0] += 61.0
    v3 = resolve_secret_ref(ref, cache=cache, timeout_s=3.0, runner=fake_runner)
    assert v3 == secret
    assert len(calls) == 2


def test_cmd_secret_resolver_real_subprocess_and_error_handling() -> None:
    clear_secret_cache()
    secret = _synth_key("real-subproc-777")
    ref = f'!{sys.executable} -c "print(\'{secret}\')"'
    cache = SecretResolverCache()
    assert resolve_secret_ref(ref, cache=cache, timeout_s=5.0) == secret

    # Timeout error
    def timeout_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    with pytest.raises(ConfigError, match="таймаут"):
        resolve_secret_ref("!slow-helper", cache=SecretResolverCache(), timeout_s=0.5, runner=timeout_runner)

    # Non-zero exit code
    def fail_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 2, stdout="", stderr="boom")

    with pytest.raises(ConfigError, match="кодом 2"):
        resolve_secret_ref("!failing-helper", cache=SecretResolverCache(), runner=fail_runner)

    # Empty output
    def empty_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, stdout="\n", stderr="")

    with pytest.raises(ConfigError, match="пустое"):
        resolve_secret_ref("!empty-helper", cache=SecretResolverCache(), runner=empty_runner)

    # Invalid command syntax rejected at config parse time
    with pytest.raises(ConfigError):
        parse({"model": {"base_url": "http://127.0.0.1:9/v1", "model": "m", "key_file": "!"}})
    with pytest.raises(ConfigError):
        parse({"model": {"base_url": "http://127.0.0.1:9/v1", "model": "m", "key_file": '!unclosed "quote'}})


def test_http_model_uses_env_secret_ref_and_host_gateway_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = _synth_key("http-auth-111")
    monkeypatch.setenv("SQWIDIX_TEST_API_KEY", secret)
    received_headers: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            for k, v in self.headers.items():
                received_headers[k.lower()] = v
            body = json.dumps({"object": "list", "data": [{"id": "m1"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            return

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as srv:
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            cfg = ModelConfig(
                base_url=f"http://127.0.0.1:{srv.server_port}/v1",
                model="m1",
                key_file="env:SQWIDIX_TEST_API_KEY",
            )
            model = HttpModel(cfg, gateway_headers={"X-Gateway-Tenant": "acme-42", "X-Custom-Route": "eu-west"})
            assert model.check() is True
            assert received_headers.get("authorization") == f"Bearer {secret}"
            assert received_headers.get("x-gateway-tenant") == "acme-42"
            assert received_headers.get("x-custom-route") == "eu-west"
        finally:
            srv.shutdown()
            t.join(timeout=5)


# ---------------------------------------------------------------------------
# H08-S08-12: Optional 1-step save-time route check (rate-limited, offline skip)
#             & host-only gateway headers stripped from agent child env
# ---------------------------------------------------------------------------


def test_validate_route_on_save_offline_skip_and_rate_limiting() -> None:
    probe_calls: list[str] = []

    def fake_probe(route: ModelConfig, timeout: float) -> tuple[bool, str]:
        probe_calls.append(route.model)
        return True, f"{route.base_url} -> {route.model} (model_listed)"

    now = [1000.0]
    limiter = RouteValidationRateLimiter(min_interval_s=15.0, clock=lambda: now[0])
    route_a = ModelConfig(base_url="http://127.0.0.1:9001/v1", model="alpha")
    route_b = ModelConfig(base_url="http://127.0.0.1:9001/v1", model="beta")

    # Offline config skips check cleanly and does NOT consume rate-limit quota
    res_off = validate_route_on_save(route_a, offline=True, rate_limiter=limiter, probe_fn=fake_probe)
    assert res_off.ok and res_off.skipped and not res_off.rate_limited
    assert probe_calls == []

    # First live check succeeds
    res1 = validate_route_on_save(route_a, rate_limiter=limiter, probe_fn=fake_probe)
    assert res1.ok and not res1.skipped and not res1.rate_limited
    assert probe_calls == ["alpha"]

    # Immediate repeat on same route is rate-limited
    now[0] += 5.0
    res2 = validate_route_on_save(route_a, rate_limiter=limiter, probe_fn=fake_probe)
    assert not res2.ok and res2.rate_limited
    assert res2.retry_after_s is not None and pytest.approx(res2.retry_after_s, abs=0.01) == 10.0
    assert probe_calls == ["alpha"]

    # Different route is NOT blocked by route_a's rate limit
    res_b = validate_route_on_save(route_b, rate_limiter=limiter, probe_fn=fake_probe)
    assert res_b.ok and not res_b.rate_limited
    assert probe_calls == ["alpha", "beta"]

    # After interval elapses, route_a is allowed again
    now[0] += 10.5
    res3 = validate_route_on_save(route_a, rate_limiter=limiter, probe_fn=fake_probe)
    assert res3.ok and not res3.rate_limited
    assert probe_calls == ["alpha", "beta", "alpha"]


def test_gateway_headers_host_only_and_stripped_from_child_env() -> None:
    valid = validate_gateway_headers({"X-Gateway-Id": "gw-1", "CF-Access-Client-Id": "cid"})
    assert valid == {"X-Gateway-Id": "gw-1", "CF-Access-Client-Id": "cid"}

    with pytest.raises(ValueError):
        validate_gateway_headers({"Bad Header": "v"})
    with pytest.raises(ValueError):
        validate_gateway_headers({"X-Ok": "line1\r\nInjected: evil"})

    built = build_host_transport_headers(gateway_headers=valid, api_key=_synth_key("hdr-test"))
    assert built["Content-Type"] == "application/json"
    assert built["X-Gateway-Id"] == "gw-1"
    assert built["Authorization"].startswith("Bearer sk-")

    child_env = strip_gateway_headers_from_env(
        {
            "PATH": "/usr/bin",
            "HOME": "/home/user",
            "SQWIDIX_GATEWAY_HEADERS": '{"X-Gateway-Id":"gw-1"}',
            "SQWIDIX_GATEWAY_HEADER_X_TENANT": "secret-tenant",
            "SQWIDIX_PROVIDER_HEADER_FOO": "bar",
            "OPENAI_EXTRA_HEADERS": "secret",
            "X_GATEWAY_ID": "gw-1",
            "HTTP_CF_ACCESS_CLIENT_ID": "cid",
        },
        extra_header_names=("X-Gateway-Id", "CF-Access-Client-Id"),
    )
    assert child_env == {"PATH": "/usr/bin", "HOME": "/home/user"}


# ---------------------------------------------------------------------------
# H08-S09-05: Stream `start` event buffering, B29 preservation, typed cooldowns,
#             and zero-cost endpoint reachability checks
# ---------------------------------------------------------------------------


def test_stream_start_buffer_seamless_failover_no_premature_start() -> None:
    events: list[dict[str, Any]] = []

    class FailBeforeChunkHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            # Stream drops before any real content delta arrives (only empty role delta)
            self.wfile.write(b'data: {"id":"c1","choices":[{"delta":{"role":"assistant"}}]}\n\n')
            self.wfile.flush()

        def log_message(self, *args: object) -> None:
            return

    class SuccessStreamHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b'data: {"id":"c2","choices":[{"delta":{"content":"Hello "}}]}\n\n')
            self.wfile.write(b'data: {"id":"c2","choices":[{"delta":{"content":"world"},"finish_reason":"stop"}]}\n\n')
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

        def log_message(self, *args: object) -> None:
            return

    with (
        http.server.ThreadingHTTPServer(("127.0.0.1", 0), FailBeforeChunkHandler) as s1,
        http.server.ThreadingHTTPServer(("127.0.0.1", 0), SuccessStreamHandler) as s2,
    ):
        t1 = threading.Thread(target=s1.serve_forever, daemon=True)
        t2 = threading.Thread(target=s2.serve_forever, daemon=True)
        t1.start()
        t2.start()
        try:
            primary_cfg = ModelConfig(base_url=f"http://127.0.0.1:{s1.server_port}/v1", model="p1", stream=True)
            fallback_cfg = ModelConfig(base_url=f"http://127.0.0.1:{s2.server_port}/v1", model="p2", stream=True)
            fb = FallbackModel(primary_cfg, fallback_cfg, on_stream_event=events.append)
            reply = fb.complete([{"role": "user", "content": "hi"}])
            assert reply.text == "Hello world"
            assert reply.used_fallback is True

            # Exactly ONE start event, emitted ONLY for p2 (never prematurely for failed p1)
            starts = [e for e in events if e["event"] == "start"]
            assert len(starts) == 1
            assert starts[0]["model"] == "p2"
            assert [e["event"] for e in events] == ["start", "chunk", "chunk", "end"]
            assert "".join(e["delta"] for e in events if e["event"] == "chunk") == "Hello world"
        finally:
            s1.shutdown()
            s2.shutdown()
            t1.join(timeout=5)
            t2.join(timeout=5)


def test_b29_single_provider_http_502_has_no_implicit_retry() -> None:
    calls: list[str] = []

    class BadGatewayHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            calls.append(self.path)
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(502)
            self.end_headers()

        def log_message(self, *args: object) -> None:
            return

    events: list[dict[str, Any]] = []
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), BadGatewayHandler) as srv:
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            model = HttpModel(
                ModelConfig(base_url=f"http://127.0.0.1:{srv.server_port}/v1", model="solo", timeout=2.0),
                on_stream_event=events.append,
            )
            orch = FailoverOrchestrator([FailoverCandidate("solo", model, "solo")], on_stream_event=events.append)
            with pytest.raises(ModelUnavailable) as exc_info:
                orch.complete([{"role": "user", "content": "ping"}])
            assert exc_info.value.status == 502
            assert calls == ["/v1/chat/completions"]
            assert events == []
        finally:
            srv.shutdown()
            t.join(timeout=5)


def test_typed_cooldowns_auth_daily_cap_rate_limit_deterministic_clock() -> None:
    # 2026-12-14T22:30:00 UTC -> next midnight UTC is 5400s away (1.5 hours)
    start_epoch = datetime(2026, 12, 14, 22, 30, 0, tzinfo=timezone.utc).timestamp()
    now = [start_epoch]
    tracker = ProviderCooldownTracker(clock=lambda: now[0])

    assert pytest.approx(seconds_until_next_utc_midnight(start_epoch), abs=1e-6) == 5400.0

    # auth: 6 hours (21600s)
    e_auth = tracker.record("prov-auth", CooldownKind.AUTH, reason="401")
    assert e_auth.kind is CooldownKind.AUTH
    assert pytest.approx(tracker.remaining_s("prov-auth"), abs=1e-6) == AUTH_COOLDOWN_S == 21600.0

    # daily_cap: until next 00:00 UTC
    e_cap = tracker.record("prov-cap", CooldownKind.DAILY_CAP, reason="quota")
    assert e_cap.kind is CooldownKind.DAILY_CAP
    assert pytest.approx(tracker.remaining_s("prov-cap"), abs=1e-6) == 5400.0

    # rate_limit: 60s
    e_rl = tracker.record("prov-rl", CooldownKind.RATE_LIMIT, reason="429")
    assert e_rl.kind is CooldownKind.RATE_LIMIT
    assert pytest.approx(tracker.remaining_s("prov-rl"), abs=1e-6) == RATE_LIMIT_COOLDOWN_S == 60.0

    # Advance 59s: all three still active
    now[0] = start_epoch + 59.0
    assert tracker.is_cooling_down("prov-rl")
    assert tracker.is_cooling_down("prov-cap")
    assert tracker.is_cooling_down("prov-auth")

    # Advance to +60s: rate_limit expired, others still active
    now[0] = start_epoch + 60.0
    assert not tracker.is_cooling_down("prov-rl")
    assert tracker.is_cooling_down("prov-cap")
    assert tracker.is_cooling_down("prov-auth")

    # Advance to 2026-12-15T00:00:00 UTC (+5400s): daily_cap expired, auth still active
    now[0] = start_epoch + 5400.0
    assert not tracker.is_cooling_down("prov-cap")
    assert tracker.is_cooling_down("prov-auth")

    # Advance to +21600s: auth expired
    now[0] = start_epoch + 21600.0
    assert not tracker.is_cooling_down("prov-auth")
    assert tracker.active_cooldowns() == {}


def test_failover_orchestrator_skips_cooled_providers_and_buffers_start() -> None:
    now = [1000.0]
    tracker = ProviderCooldownTracker(clock=lambda: now[0])
    events: list[dict[str, Any]] = []

    class AuthFailModel:
        def __init__(self) -> None:
            self.calls = 0

        def complete(self, messages: list[dict[str, str]]) -> ModelReply:
            self.calls += 1
            raise ModelUnavailable(usage_uncertain=False, status=401, kind="access_denied")

        def check(self) -> bool:
            return False

    class OkModel:
        def __init__(self, text: str) -> None:
            self.text = text
            self.calls = 0

        def complete(self, messages: list[dict[str, str]]) -> ModelReply:
            self.calls += 1
            return ModelReply(self.text, 5, 3, finish_reason="stop")

        def check(self) -> bool:
            return True

    m1 = AuthFailModel()
    m2 = OkModel("ok-from-backup")
    orch = FailoverOrchestrator(
        [
            FailoverCandidate("primary", m1, "m1"),
            FailoverCandidate("backup", m2, "m2"),
        ],
        cooldowns=tracker,
        on_stream_event=events.append,
    )

    cand, reply = orch.complete([{"role": "user", "content": "hi"}])
    assert cand.provider_id == "backup"
    assert reply.text == "ok-from-backup"
    assert m1.calls == 1 and m2.calls == 1
    assert tracker.is_cooling_down("primary")
    assert tracker.get("primary").kind is CooldownKind.AUTH  # type: ignore[union-attr]
    assert [e["event"] for e in events] == ["start", "chunk", "end"]
    assert events[0]["provider"] == "backup"

    # Second call skips cooling-down primary directly without calling m1 again
    cand2, _ = orch.complete([{"role": "user", "content": "hi2"}])
    assert cand2.provider_id == "backup"
    assert m1.calls == 1 and m2.calls == 2


def test_stream_start_buffer_unit_semantics() -> None:
    emitted: list[dict[str, Any]] = []
    buf = StreamStartBuffer(emitted.append)
    buf.buffer_start({"event": "start", "provider": "p1"})
    assert buf.has_buffered_start and not buf.started
    assert emitted == []

    buf.discard()
    assert not buf.has_buffered_start and not buf.started
    assert emitted == []

    buf.buffer_start({"event": "start", "provider": "p2"})
    buf.emit_chunk({"event": "chunk", "delta": "hi"})
    buf.emit_end({"event": "end"})
    assert buf.started
    assert emitted == [
        {"event": "start", "provider": "p2"},
        {"event": "chunk", "delta": "hi"},
        {"event": "end"},
    ]


def test_zero_cost_endpoint_reachability_head_and_models_fallback() -> None:
    requests_seen: list[tuple[str, str]] = []

    class HeadOkHandler(http.server.BaseHTTPRequestHandler):
        def do_HEAD(self) -> None:  # noqa: N802
            requests_seen.append(("HEAD", self.path))
            self.send_response(200)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            requests_seen.append(("POST", self.path))
            self.send_response(500)
            self.end_headers()

        def log_message(self, *args: object) -> None:
            return

    class Head405GetModelsHandler(http.server.BaseHTTPRequestHandler):
        def do_HEAD(self) -> None:  # noqa: N802
            requests_seen.append(("HEAD", self.path))
            self.send_response(405)
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            requests_seen.append(("GET", self.path))
            body = json.dumps({"object": "list", "data": []}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            return

    with (
        http.server.ThreadingHTTPServer(("127.0.0.1", 0), HeadOkHandler) as s_head,
        http.server.ThreadingHTTPServer(("127.0.0.1", 0), Head405GetModelsHandler) as s_get,
    ):
        t1 = threading.Thread(target=s_head.serve_forever, daemon=True)
        t2 = threading.Thread(target=s_get.serve_forever, daemon=True)
        t1.start()
        t2.start()
        try:
            url1 = f"http://127.0.0.1:{s_head.server_port}/v1"
            url2 = f"http://127.0.0.1:{s_get.server_port}/v1"
            section = build_doctor_endpoints_section({"primary": url1, "fallback": url2}, timeout=3.0)
            assert section["ok"] is True
            assert section["zero_cost"] is True
            assert section["endpoints"]["primary"]["probe_method"] == "HEAD"
            assert section["endpoints"]["primary"]["dns_ok"] is True
            assert section["endpoints"]["primary"]["tcp_ok"] is True
            assert section["endpoints"]["primary"]["http_ok"] is True
            assert section["endpoints"]["fallback"]["probe_method"] == "GET /models"
            assert section["endpoints"]["fallback"]["ok"] is True
            # Never makes any billable POST /chat/completions call
            assert all(method != "POST" for method, _ in requests_seen)
            assert all("/chat/completions" not in path for _, path in requests_seen)
        finally:
            s_head.shutdown()
            s_get.shutdown()
            t1.join(timeout=5)
            t2.join(timeout=5)


def test_zero_cost_endpoint_reachability_error_paths() -> None:
    def dns_fail(_host: str, _port: int) -> None:
        raise OSError("name resolution failed")

    rep_dns = check_endpoint_reachability("https://provider.example/v1", dns_resolver=dns_fail)
    assert not rep_dns.ok and not rep_dns.dns_ok and not rep_dns.tcp_ok and not rep_dns.http_ok
    assert rep_dns.zero_cost is True

    def tcp_fail(_addr: tuple[str, int], _timeout: float) -> None:
        raise ConnectionRefusedError("refused")

    rep_tcp = check_endpoint_reachability(
        "https://provider.example/v1",
        dns_resolver=lambda _h, _p: [],
        tcp_connector=tcp_fail,
    )
    assert not rep_tcp.ok and rep_tcp.dns_ok and not rep_tcp.tcp_ok and not rep_tcp.http_ok

    rep_bad = check_endpoint_reachability("ftp://bad.example/v1")
    assert not rep_bad.ok and "invalid" in rep_bad.detail
