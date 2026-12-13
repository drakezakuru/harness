"""Offline unit and concurrency tests for `harness_remote.web_auth` (`S138-06`)."""

from __future__ import annotations

import concurrent.futures
import os
import secrets
import stat
import threading
from pathlib import Path

import pytest

from harness_remote.web_auth import (
    BootstrapTokenStore,
    PairingLimitError,
    PairingRateLimitedError,
    PairingStore,
    WebAuthConfig,
    WebAuthConfigError,
    WebAuthGate,
    WebAuthHostError,
    WebAuthOriginError,
    WebAuthPairingError,
    WebAuthTokenError,
    extract_cookie_from_header,
    format_set_cookie,
    is_loopback_host,
    is_request_https,
    sign_session_cookie,
    validate_host_header,
    validate_origin_header,
    validate_web_bind_host,
    verify_session_cookie,
)


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


def _test_key(seed: int = 1) -> bytes:
    return bytes((i + seed) % 256 for i in range(32))


@pytest.mark.parametrize(
    "bad_host",
    [
        "",
        "   ",
        "*",
        "*.*",
        "0.0.0.0",
        "::",
        "::0",
        "[::]",
        "[::0]",
        "0:0:0:0:0:0:0:0",
        "::ffff:0.0.0.0",
        "0",
        "127.0.0.1:8080",
        "http://127.0.0.1",
        "user@127.0.0.1",
        "127.0.0.1\n",
        "[127.0.0.1]",
        "[::1",
        "224.0.0.1",
    ],
)
def test_validate_web_bind_host_always_rejects_wildcards_and_malformed(bad_host: str) -> None:
    for allow_non_loopback in (False, True):
        with pytest.raises(WebAuthConfigError) as exc_info:
            validate_web_bind_host(bad_host, allow_non_loopback=allow_non_loopback)
        assert isinstance(exc_info.value, ValueError)


@pytest.mark.parametrize(
    ("raw_host", "expected"),
    [
        ("127.0.0.1", "127.0.0.1"),
        ("127.0.0.2", "127.0.0.2"),
        ("::1", "::1"),
        ("[::1]", "::1"),
        ("localhost", "localhost"),
        ("LOCALHOST", "localhost"),
    ],
)
def test_validate_web_bind_host_allows_loopback_by_default(raw_host: str, expected: str) -> None:
    assert validate_web_bind_host(raw_host) == expected
    assert is_loopback_host(raw_host) is True


@pytest.mark.parametrize(
    ("non_loopback", "expected"),
    [
        ("192.168.1.25", "192.168.1.25"),
        ("10.20.30.40", "10.20.30.40"),
        ("2001:db8::42", "2001:db8::42"),
        ("[2001:db8::42]", "2001:db8::42"),
        ("gateway.internal", "gateway.internal"),
    ],
)
def test_validate_web_bind_host_requires_opt_in_for_non_loopback(
    non_loopback: str, expected: str
) -> None:
    assert is_loopback_host(non_loopback) is False
    with pytest.raises(WebAuthConfigError, match="allow_non_loopback"):
        validate_web_bind_host(non_loopback, allow_non_loopback=False)
    assert validate_web_bind_host(non_loopback, allow_non_loopback=True) == expected


def test_bootstrap_token_single_use_expiry_and_atomic_concurrency() -> None:
    clock = FakeClock()
    gate = WebAuthGate(
        WebAuthConfig(bind_host="127.0.0.1", port=8080),
        signing_key=_test_key(),
        clock=clock,
    )

    boot_val = gate.issue_bootstrap_token(ttl_seconds=300)
    issued = gate.exchange_bootstrap_token(boot_val)
    assert issued.headers["Cache-Control"] == "no-store"
    assert issued.headers["Set-Cookie"] == issued.set_cookie
    assert "HttpOnly" in issued.set_cookie
    assert "SameSite=Lax" in issued.set_cookie
    assert "Path=/" in issued.set_cookie
    assert "Secure" not in issued.set_cookie

    claims = gate.verify_session_cookie(issued.cookie_value)
    assert claims.session_id == issued.session_id
    assert claims.subject == "owner_bootstrap"

    # Second exchange of the same bootstrap token must fail.
    with pytest.raises(WebAuthTokenError) as reuse_err:
        gate.exchange_bootstrap_token(boot_val)
    assert boot_val not in str(reuse_err.value)

    # Expired token must fail and be purged.
    exp_val = gate.issue_bootstrap_token(ttl_seconds=120)
    clock.advance(120.0)
    with pytest.raises(WebAuthTokenError) as exp_err:
        gate.exchange_bootstrap_token(exp_val)
    assert exp_val not in str(exp_err.value)
    assert gate.bootstrap_store.pending_count() == 0

    # Concurrent exchange race: strictly one succeeds.
    race_val = gate.issue_bootstrap_token(ttl_seconds=300)
    barrier = threading.Barrier(8)

    def _worker() -> bool:
        barrier.wait()
        try:
            gate.exchange_bootstrap_token(race_val)
            return True
        except WebAuthTokenError:
            return False

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: _worker(), range(8)))
    assert results.count(True) == 1
    assert results.count(False) == 7


def test_bootstrap_store_direct_exchange_and_tamper_rejection() -> None:
    clock = FakeClock()
    store = BootstrapTokenStore(signing_key=_test_key(2), clock=clock)
    issued_val = store.issue_bootstrap_token(ttl_seconds=60)
    res = store.exchange_bootstrap_token(issued_val, scheme="https")
    assert res.secure is True
    assert "; Secure;" in res.set_cookie
    assert res.headers["Cache-Control"] == "no-store"

    with pytest.raises(WebAuthTokenError):
        store.exchange_bootstrap_token(issued_val)
    with pytest.raises(WebAuthTokenError):
        store.consume_bootstrap_token("")
    with pytest.raises(WebAuthTokenError):
        store.consume_bootstrap_token("bad token with space")


def test_session_cookie_signing_verification_and_secure_proxy_rules() -> None:
    clock = FakeClock()
    key = _test_key(3)
    signed = sign_session_cookie(key, session_id="sid-1", ttl_seconds=600, now=clock())
    claims = verify_session_cookie(signed, key, now=clock())
    assert claims.session_id == "sid-1"
    assert claims.expires_at == clock() + 600

    # Tampered signature or payload rejected.
    payload_part, sig_part = signed.split(".")
    flipped = ("A" if sig_part[0] != "A" else "B") + sig_part[1:]
    with pytest.raises(WebAuthTokenError) as tamper_err:
        verify_session_cookie(f"{payload_part}.{flipped}", key, now=clock())
    assert signed not in str(tamper_err.value)

    # Wrong signing key rejected.
    with pytest.raises(WebAuthTokenError):
        verify_session_cookie(signed, _test_key(99), now=clock())

    # Expired cookie rejected.
    with pytest.raises(WebAuthTokenError):
        verify_session_cookie(signed, key, now=clock() + 600.0)

    # Automatic Secure flag:
    # 1. Plain HTTP without proxy -> no Secure.
    plain = format_set_cookie(signed, scheme="http", headers={"X-Forwarded-Proto": "https"})
    assert "Secure" not in plain
    assert "HttpOnly" in plain and "SameSite=Lax" in plain and "Path=/" in plain

    # 2. Untrusted remote_addr with spoofed X-Forwarded-Proto -> no Secure.
    spoofed = format_set_cookie(
        signed,
        scheme="http",
        headers={"X-Forwarded-Proto": "https"},
        remote_addr="203.0.113.9",
        trusted_proxies=("127.0.0.1", "10.0.0.0/8"),
    )
    assert "Secure" not in spoofed

    # 3. Trusted proxy with X-Forwarded-Proto: https -> Secure added automatically.
    proxied = format_set_cookie(
        signed,
        scheme="http",
        headers={"x-forwarded-proto": "https"},
        remote_addr="10.1.2.3",
        trusted_proxies=("127.0.0.1", "10.0.0.0/8"),
    )
    assert "; Secure;" in proxied

    # 4. Direct HTTPS -> Secure added automatically.
    direct_https = format_set_cookie(signed, scheme="https")
    assert "; Secure;" in direct_https
    assert is_request_https(is_https=True) is True


def test_pairing_store_persistence_0600_limits_and_rate_limiting(tmp_path: Path) -> None:
    clock = FakeClock()
    state_file = tmp_path / "nested" / "pairing.json"
    store = PairingStore(
        storage_path=state_file,
        default_ttl_seconds=180.0,
        max_pending=2,
        max_attempts=3,
        lockout_seconds=60.0,
        clock=clock,
    )

    p1 = store.create_pairing_code(label="tablet")
    p2 = store.create_pairing_code(label="laptop")
    assert "-" in p1.code
    assert p1.code not in repr(p1)
    assert p1.code not in repr(store)

    # File permissions must be strictly 0600 and plaintext code must not appear on disk.
    assert state_file.exists()
    assert stat.S_IMODE(state_file.stat().st_mode) == 0o600
    disk_text = state_file.read_text(encoding="utf-8")
    assert p1.code not in disk_text
    assert p1.code.replace("-", "") not in disk_text

    # Pending cap enforced.
    with pytest.raises(PairingLimitError):
        store.create_pairing_code()

    # Reload from disk into a fresh instance and redeem normalized code (lowercase without hyphen).
    reloaded = PairingStore(
        storage_path=state_file,
        default_ttl_seconds=180.0,
        max_pending=2,
        max_attempts=3,
        lockout_seconds=60.0,
        clock=clock,
    )
    redemption = reloaded.redeem_pairing_code(p1.code.replace("-", "").lower(), client_id="browser-2")
    assert redemption.code_id == p1.code_id
    assert redemption.label == "tablet"

    # Single-use: second redemption fails and triggers attempt tracking.
    with pytest.raises(WebAuthPairingError) as second_err:
        reloaded.redeem_pairing_code(p1.code, client_id="browser-2")
    assert p1.code not in str(second_err.value)

    # Brute-force protection: 2nd failure -> invalid, 3rd failure -> rate_limited lockout.
    with pytest.raises(WebAuthPairingError):
        reloaded.redeem_pairing_code("ZZZZ-9999", client_id="attacker")
    with pytest.raises(WebAuthPairingError):
        reloaded.redeem_pairing_code("ZZZZ-9998", client_id="attacker")
    with pytest.raises(PairingRateLimitedError) as rl_err:
        reloaded.redeem_pairing_code("ZZZZ-9997", client_id="attacker")
    assert rl_err.value.code == "rate_limited"
    assert rl_err.value.retry_after == pytest.approx(60.0)

    # Even the real code p2 is blocked for the locked-out client (and survives disk reload).
    reloaded_again = PairingStore(
        storage_path=state_file,
        default_ttl_seconds=180.0,
        max_pending=2,
        max_attempts=3,
        lockout_seconds=60.0,
        clock=clock,
    )
    with pytest.raises(PairingRateLimitedError):
        reloaded_again.redeem_pairing_code(p2.code, client_id="attacker")

    # Different client is not locked out? No, p2 works after lockout expires even for attacker.
    clock.advance(60.0)
    ok = reloaded_again.redeem_pairing_code(p2.code, client_id="attacker")
    assert ok.code_id == p2.code_id
    assert reloaded_again.pending_count() == 0


def test_pairing_store_no_secrets_in_diagnostics(tmp_path: Path) -> None:
    clock = FakeClock()
    gate = WebAuthGate(
        WebAuthConfig(
            bind_host="127.0.0.1",
            port=8443,
            scheme="https",
            pairing_storage_path=tmp_path / "pairings.json",
        ),
        signing_key=_test_key(7),
        clock=clock,
    )
    boot = gate.issue_bootstrap_token()
    pair = gate.create_pairing_code(label="phone")
    diag_str = str(gate.diagnostics())
    assert boot not in diag_str
    assert pair.code not in diag_str
    assert pair.code.replace("-", "") not in diag_str
    assert os.stat(tmp_path / "pairings.json").st_mode & 0o777 == 0o600


def test_host_and_origin_fences() -> None:
    # Host fence: valid & DNS rebinding protection.
    assert validate_host_header("127.0.0.1:8080", allowed_hosts=["127.0.0.1"], allowed_port=8080) == "127.0.0.1:8080"
    assert validate_host_header("[0:0:0:0:0:0:0:1]:8080", allowed_hosts=["::1"], allowed_port=8080) == "[::1]:8080"

    for bad_host in (
        None,
        "",
        "evil.example:8080",
        "127.0.0.1:9999",
        "127.0.0.1",
        "evil.com@127.0.0.1:8080",
        "::1:8080",
        "127.0.0.1:8080, evil.com",
    ):
        with pytest.raises(WebAuthHostError):
            validate_host_header(bad_host, allowed_hosts=["127.0.0.1", "::1"], allowed_port=8080)

    # Origin fence:
    # Safe GET without Origin allowed.
    assert validate_origin_header(
        None,
        allowed_hosts=["127.0.0.1"],
        allowed_port=8080,
        expected_scheme="http",
        method="GET",
    ) is None

    # Origin: null always rejected (even on GET).
    for method, is_ws in (("GET", False), ("POST", False), ("GET", True)):
        with pytest.raises(WebAuthOriginError):
            validate_origin_header(
                "null",
                allowed_hosts=["127.0.0.1"],
                allowed_port=8080,
                expected_scheme="http",
                method=method,
                is_websocket=is_ws,
            )

    # Unsafe methods & WebSocket upgrade require matching scheme+host+port.
    for unsafe_method in ("POST", "PUT", "PATCH", "DELETE"):
        with pytest.raises(WebAuthOriginError):
            validate_origin_header(
                None,
                allowed_hosts=["127.0.0.1"],
                allowed_port=8080,
                expected_scheme="http",
                method=unsafe_method,
            )
        assert validate_origin_header(
            "http://127.0.0.1:8080",
            allowed_hosts=["127.0.0.1"],
            allowed_port=8080,
            expected_scheme="http",
            method=unsafe_method,
        ) == "http://127.0.0.1:8080"

    # WebSocket upgrade check.
    with pytest.raises(WebAuthOriginError):
        validate_origin_header(
            "http://evil.example:8080",
            allowed_hosts=["127.0.0.1"],
            allowed_port=8080,
            expected_scheme="ws",
            method="GET",
            is_websocket=True,
        )
    assert validate_origin_header(
        "http://127.0.0.1:8080",
        allowed_hosts=["127.0.0.1"],
        allowed_port=8080,
        expected_scheme="ws",
        method="GET",
        is_websocket=True,
    ) == "http://127.0.0.1:8080"

    # Scheme / port / path mismatches rejected.
    for bad_origin in (
        "https://127.0.0.1:8080",
        "http://127.0.0.1:8081",
        "http://127.0.0.1:8080/path",
        "http://127.0.0.1:8080?x=1",
        "javascript:alert(1)",
    ):
        with pytest.raises(WebAuthOriginError):
            validate_origin_header(
                bad_origin,
                allowed_hosts=["127.0.0.1"],
                allowed_port=8080,
                expected_scheme="http",
                method="POST",
            )


def test_web_auth_gate_end_to_end_gateway_flow(tmp_path: Path) -> None:
    clock = FakeClock()
    gate = WebAuthGate(
        WebAuthConfig(
            bind_host="127.0.0.1",
            port=8080,
            allowed_hosts=("127.0.0.1", "localhost"),
            trusted_proxies=("127.0.0.1",),
            pairing_storage_path=tmp_path / "pair.json",
        ),
        signing_key=secrets.token_bytes(32),
        clock=clock,
    )

    # 1. Owner exchanges one-time bootstrap token over trusted HTTPS proxy.
    boot = gate.issue_bootstrap_token()
    owner_session = gate.exchange_bootstrap_token(
        boot,
        headers={"X-Forwarded-Proto": "https"},
        remote_addr="127.0.0.1",
    )
    assert owner_session.secure is True
    assert "; Secure;" in owner_session.set_cookie
    assert owner_session.headers["Cache-Control"] == "no-store"

    cookie_hdr = f"other=1; {gate.config.cookie_name}={owner_session.cookie_value}"
    assert extract_cookie_from_header(cookie_hdr, gate.config.cookie_name) == owner_session.cookie_value

    # 2. Authorized POST and WebSocket upgrade through trusted proxy.
    post_ok = gate.authorize_request(
        method="POST",
        headers={
            "Host": "localhost:8080",
            "Origin": "https://localhost:8080",
            "Cookie": cookie_hdr,
            "X-Forwarded-Proto": "https",
        },
        remote_addr="127.0.0.1",
    )
    assert post_ok.allowed is True
    assert post_ok.status_code == 200
    assert post_ok.is_https is True
    assert post_ok.session is not None
    assert post_ok.session.subject == "owner_bootstrap"

    ws_ok = gate.authorize_request(
        method="GET",
        headers={
            "Host": "127.0.0.1:8080",
            "Origin": "http://127.0.0.1:8080",
            "Upgrade": "websocket",
            "Cookie": cookie_hdr,
        },
    )
    assert ws_ok.allowed is True
    assert ws_ok.status_code == 200

    # 3. Second browser pairs using pairing code and gets its own session cookie.
    pair_info = gate.create_pairing_code(label="second-browser")
    second_session = gate.redeem_pairing_code(pair_info.code, client_id="second")
    second_cookie_hdr = f"{gate.config.cookie_name}={second_session.cookie_value}"
    get_ok = gate.authorize_request(
        method="GET",
        headers={"Host": "127.0.0.1:8080", "Cookie": second_cookie_hdr},
    )
    assert get_ok.allowed is True
    assert get_ok.session is not None
    assert get_ok.session.subject == "paired_browser"
    assert get_ok.session.claims["device"] == "second-browser"

    # 4. Rejections: DNS rebinding Host -> 403, Origin null -> 403, missing cookie -> 401.
    rebind_deny = gate.authorize_request(
        method="GET",
        headers={"Host": "rebind.invalid:8080", "Cookie": cookie_hdr},
    )
    assert rebind_deny.allowed is False and rebind_deny.status_code == 403

    null_origin_deny = gate.authorize_request(
        method="POST",
        headers={"Host": "127.0.0.1:8080", "Origin": "null", "Cookie": cookie_hdr},
    )
    assert null_origin_deny.allowed is False and null_origin_deny.status_code == 403

    unauth_deny = gate.authorize_request(
        method="GET",
        headers={"Host": "127.0.0.1:8080"},
    )
    assert unauth_deny.allowed is False and unauth_deny.status_code == 401


def test_ipv6_gate_host_and_origin_end_to_end() -> None:
    gate = WebAuthGate(WebAuthConfig(bind_host="[::1]", port=8080), signing_key=_test_key(11))
    assert gate.config.bind_host == "::1"
    boot = gate.issue_bootstrap_token()
    session = gate.exchange_bootstrap_token(boot)
    decision = gate.authorize_request(
        method="POST",
        headers={
            "Host": "[::1]:8080",
            "Origin": "http://[::1]:8080",
            "Cookie": f"{gate.config.cookie_name}={session.cookie_value}",
        },
    )
    assert decision.allowed is True
    assert decision.host == "[::1]:8080"
    assert decision.origin == "http://[::1]:8080"
