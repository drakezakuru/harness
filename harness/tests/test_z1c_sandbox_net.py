"""Comprehensive tests for Wave 3 Zone Z1C-SANDBOX-NET (Sqwidix 0.1.4.1).

Covers:
1. H08-S01-03: Sandbox isolation boundary self-verification (`verify_sandbox_boundaries`,
   `require_sandbox_boundaries`, `diagnostics` surfacing for `sandbox --verify` / `doctor --verify-sandbox`).
2. H08-S03-05: Explicit sandbox enforcement completeness (`"full"` vs `"partial"` vs `"none"`),
   fail-closed `require_full_isolation=True`, structured session event payloads, and
   `doctor` / `execution-policy` report surfacing.
3. H08-S02-09: Local scoping of network policy (`NetworkPolicy`, `scope_network_policy`,
   `config.NetworkConfig`, `config.scope_network_config`, `NetworkGate` policy enforcement).
4. H08-S04-12: Non-canonical IPv4 literal unwrapping (hex, octal, integer, shorthand),
   DNS IP pinning (`resolve_and_pin_host` / `PinnedEndpoint`), per-origin approval store/check
   (`OriginApprovalPolicy` / `check_origin_approval`), and high-entropy / oversized query string
   exfiltration detection (`inspect_query_exfiltration`, `enforce_query_exfiltration`).
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
from pathlib import Path

import pytest

from sqwidix import config as cfg_mod
from sqwidix.diagnostics import (
    build_diagnostic_bundle,
    build_doctor_sandbox_section,
    build_execution_policy_sandbox_report,
    build_sandbox_verification_report,
)
from sqwidix.execution import (
    SANDBOX_COMPLETENESS_FULL,
    SANDBOX_COMPLETENESS_NONE,
    SANDBOX_COMPLETENESS_PARTIAL,
    NamespaceStatus,
    SandboxBackendProfile,
    SandboxBoundaryError,
    SandboxIsolationError,
    classify_sandbox_completeness,
    enforce_isolation_level,
    enforcement_completeness,
    probe_namespace_isolation,
    require_sandbox_boundaries,
    sandbox_enforcement_event,
    verify_sandbox_boundaries,
)
from sqwidix import execution_base
from sqwidix.network_gate import (
    NetworkDeniedError,
    NetworkGate,
    NetworkPolicy,
    NetworkPolicyScopeError,
    OriginApprovalPolicy,
    PinnedEndpoint,
    check_origin_approval,
    enforce_query_exfiltration,
    format_origin,
    inspect_query_exfiltration,
    parse_origin,
    resolve_and_pin_host,
    resolve_and_validate_public_ip,
    scope_network_policy,
    shannon_entropy,
    unwrap_noncanonical_ipv4,
)


# ===========================================================================
# 1. H08-S01-03: Sandbox isolation boundary self-verification
# ===========================================================================


def test_h08_s01_03_reexported_from_execution_base() -> None:
    assert execution_base.verify_sandbox_boundaries is verify_sandbox_boundaries
    assert execution_base.require_sandbox_boundaries is require_sandbox_boundaries
    assert execution_base.enforcement_completeness is enforcement_completeness
    assert execution_base.enforce_isolation_level is enforce_isolation_level
    assert execution_base.sandbox_enforcement_event is sandbox_enforcement_event
    assert execution_base.SandboxBoundaryError is SandboxBoundaryError
    assert execution_base.SandboxIsolationError is SandboxIsolationError


def test_h08_s01_03_boundary_probes_real_fs_and_fail_closed(tmp_path: Path) -> None:
    ws = tmp_path / "workdir"
    ws.mkdir()
    ro_outside = tmp_path / "readonly_outside"
    ro_outside.mkdir()
    rw_outside = tmp_path / "writable_outside"
    rw_outside.mkdir()

    # Writable outside dir: probe detects write escape and cleans up probe file.
    report_escape = verify_sandbox_boundaries(
        ws,
        outside_dir=rw_outside,
        namespace_probe=lambda: NamespaceStatus(pid_isolated=False, net_isolated=False),
    )
    assert report_escape.ok is False
    assert report_escape.workdir_write_ok is True
    assert report_escape.outside_write_blocked is False
    assert "outside_write_not_blocked" in report_escape.failures
    assert report_escape.completeness == SANDBOX_COMPLETENESS_NONE
    # Probe files must be cleaned up.
    assert list(ws.iterdir()) == []
    assert list(rw_outside.iterdir()) == []

    # Fail-closed raises SandboxBoundaryError with report attached.
    with pytest.raises(SandboxBoundaryError) as exc_info:
        require_sandbox_boundaries(
            ws,
            outside_dir=rw_outside,
            namespace_probe=lambda: NamespaceStatus(pid_isolated=False, net_isolated=False),
        )
    assert exc_info.value.report is not None
    assert exc_info.value.report.ok is False

    # Read-only outside dir (skip chmod assertion if running as root where 0o555 is still writable).
    if os.geteuid() != 0:
        ro_outside.chmod(0o555)
        try:
            report_ok = verify_sandbox_boundaries(
                ws,
                outside_dir=ro_outside,
                namespace_probe=lambda: NamespaceStatus(pid_isolated=True, net_isolated=True),
                fail_closed=True,
            )
            assert report_ok.ok is True
            assert report_ok.workdir_write_ok is True
            assert report_ok.outside_write_blocked is True
            assert report_ok.completeness == SANDBOX_COMPLETENESS_FULL
            assert report_ok.failures == ()
        finally:
            ro_outside.chmod(0o755)


def test_h08_s01_03_missing_workdir_and_outside_inside_workdir(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist"
    r1 = verify_sandbox_boundaries(
        missing,
        outside_dir=tmp_path,
        write_probe=lambda p: False,
        namespace_probe=lambda: NamespaceStatus(pid_isolated=False, net_isolated=False),
    )
    assert r1.ok is False
    assert "workdir_missing" in r1.failures

    ws = tmp_path / "ws"
    ws.mkdir()
    nested = ws / "sub"
    nested.mkdir()
    r2 = verify_sandbox_boundaries(
        ws,
        outside_dir=nested,
        write_probe=lambda p: True,
        namespace_probe=lambda: NamespaceStatus(pid_isolated=True, net_isolated=True),
    )
    assert r2.ok is False
    assert "outside_target_inside_workdir" in r2.failures


def test_h08_s01_03_command_runner_namespace_isolation_probe() -> None:
    def fake_isolated_runner(argv):
        payload = json.dumps({"pid": 1, "pid_ns": "pid:[9999999999]", "net_ns": "net:[8888888888]"})
        return subprocess.CompletedProcess(argv, 0, stdout=payload, stderr="")

    ns = probe_namespace_isolation(command_runner=fake_isolated_runner)
    assert ns.pid_isolated is True
    # net_isolated is True when /proc/self/ns/net exists and differs from child net_ns
    if os.path.exists("/proc/self/ns/net"):
        assert ns.net_isolated is True

    def fake_failing_runner(argv):
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="err")

    ns_fail = probe_namespace_isolation(command_runner=fake_failing_runner)
    assert ns_fail.pid_isolated is False
    assert ns_fail.net_isolated is False
    assert any("namespace_probe_rc:1" in d for d in ns_fail.details)


def test_h08_s01_03_diagnostics_surfacing_and_bundle(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    out = tmp_path / "outside"
    out.mkdir()

    def sandbox_write_probe(target: Path) -> bool:
        # Allow inside workdir, block outside workdir.
        resolved = target.resolve()
        return ws.resolve() in resolved.parents

    report = build_sandbox_verification_report(
        ws,
        outside_dir=out,
        backend="bwrap",
        write_probe=sandbox_write_probe,
        namespace_probe=lambda: NamespaceStatus(pid_isolated=True, net_isolated=True),
        require_full_isolation=True,
        fail_closed=True,
    )
    assert report["ok"] is True
    assert report["enforcement_completeness"] == "full"
    assert report["profile"]["backend"] == "bwrap"
    assert report["session_event"]["event"] == "sandbox_enforcement"
    assert report["session_event"]["accepted"] is True

    doctor_section = build_doctor_sandbox_section(
        ws,
        verify_sandbox=True,
        outside_dir=out,
        backend="bwrap",
        write_probe=sandbox_write_probe,
        namespace_probe=lambda: NamespaceStatus(pid_isolated=True, net_isolated=True),
    )
    assert doctor_section["verified"] is True
    assert doctor_section["ok"] is True
    assert doctor_section["enforcement_completeness"] == "full"

    bundle_path = build_diagnostic_bundle(
        tmp_path / "diag.json",
        workspace=ws,
        sandbox=doctor_section,
    )
    parsed = json.loads(bundle_path.read_text(encoding="utf-8"))
    assert parsed["sandbox"]["enforcement_completeness"] == "full"


# ===========================================================================
# 2. H08-S03-05: Explicit sandbox enforcement completeness & strict isolation
# ===========================================================================


@pytest.mark.parametrize(
    "fs,pid,net,expected",
    [
        (True, True, True, SANDBOX_COMPLETENESS_FULL),
        (True, False, False, SANDBOX_COMPLETENESS_PARTIAL),
        (True, True, False, SANDBOX_COMPLETENESS_PARTIAL),
        (False, True, True, SANDBOX_COMPLETENESS_PARTIAL),
        (False, False, False, SANDBOX_COMPLETENESS_NONE),
    ],
)
def test_h08_s03_05_enforcement_completeness_classification(
    fs: bool, pid: bool, net: bool, expected: str
) -> None:
    assert enforcement_completeness(fs_isolated=fs, pid_isolated=pid, net_isolated=net) == expected
    profile = classify_sandbox_completeness(
        backend="test-backend", fs_isolated=fs, pid_isolated=pid, net_isolated=net
    )
    assert profile.completeness == expected
    if expected == "full":
        assert profile.gaps == ()
    else:
        assert len(profile.gaps) >= 1


def test_h08_s03_05_require_full_isolation_fails_closed_on_partial(tmp_path: Path) -> None:
    partial_profile = classify_sandbox_completeness(
        backend="landlock-only", fs_isolated=True, pid_isolated=False, net_isolated=False
    )
    assert partial_profile.completeness == "partial"
    assert enforce_isolation_level(partial_profile, require_full_isolation=False) == "partial"

    with pytest.raises(SandboxIsolationError, match="partial"):
        enforce_isolation_level(partial_profile, require_full_isolation=True)

    none_profile = classify_sandbox_completeness(backend="none")
    assert none_profile.completeness == "none"
    with pytest.raises(SandboxIsolationError, match="none"):
        enforce_isolation_level(none_profile, require_full_isolation=True)

    full_profile = classify_sandbox_completeness(
        backend="bwrap", fs_isolated=True, pid_isolated=True, net_isolated=True
    )
    assert enforce_isolation_level(full_profile, require_full_isolation=True) == "full"

    # End-to-end via verify_sandbox_boundaries on a partial backend (FS isolated, no PID/net ns).
    ws = tmp_path / "ws"
    ws.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(SandboxIsolationError):
        verify_sandbox_boundaries(
            ws,
            outside_dir=out,
            backend="path-guard",
            write_probe=lambda p: ws.resolve() in p.resolve().parents,
            namespace_probe=lambda: NamespaceStatus(pid_isolated=False, net_isolated=False),
            require_full_isolation=True,
        )


def test_h08_s03_05_session_event_and_execution_policy_report(tmp_path: Path) -> None:
    partial = SandboxBackendProfile(
        backend="seatbelt",
        completeness="partial",
        fs_isolated=True,
        pid_isolated=False,
        net_isolated=True,
        gaps=("pid_namespace",),
    )
    ev = sandbox_enforcement_event(partial, require_full_isolation=True, phase="task_start")
    assert ev["event"] == "sandbox_enforcement"
    assert ev["enforcement_completeness"] == "partial"
    assert ev["gaps"] == ["pid_namespace"]
    assert ev["require_full_isolation"] is True
    assert ev["accepted"] is False

    pol_report = build_execution_policy_sandbox_report(partial, require_full_isolation=True)
    assert pol_report["enforcement_completeness"] == "partial"
    assert pol_report["strict_ok"] is False
    assert pol_report["isolated_dimensions"] == {
        "filesystem": True,
        "pid_namespace": False,
        "net_namespace": True,
    }

    with pytest.raises(SandboxIsolationError):
        build_execution_policy_sandbox_report(partial, require_full_isolation=True, fail_closed=True)

    doctor = build_doctor_sandbox_section(
        tmp_path,
        verify_sandbox=False,
        backend="seatbelt",
        fs_isolated=True,
        pid_isolated=False,
        net_isolated=True,
        require_full_isolation=True,
    )
    assert doctor["enforcement_completeness"] == "partial"
    assert doctor["ok"] is False


# ===========================================================================
# 3. H08-S02-09: Local scoping of network policy
# ===========================================================================


def test_h08_s02_09_project_cannot_weaken_global_deny() -> None:
    global_deny = NetworkPolicy(mode="deny")

    with pytest.raises(NetworkPolicyScopeError, match="weaken"):
        scope_network_policy(global_deny, NetworkPolicy(mode="allow"))

    with pytest.raises(NetworkPolicyScopeError, match="weaken"):
        scope_network_policy(global_deny, NetworkPolicy(mode="allowlist", allowed_hosts=("pypi.org",)))

    with pytest.raises(NetworkPolicyScopeError, match="widen"):
        scope_network_policy(global_deny, NetworkPolicy(mode="deny", allowed_hosts=("pypi.org",)))

    # Clamp mode (fail_closed=False) keeps deny with empty hosts.
    clamped = scope_network_policy(
        global_deny, NetworkPolicy(mode="allow", allowed_hosts=("evil.example",)), fail_closed=False
    )
    assert clamped == NetworkPolicy(mode="deny", allowed_hosts=())


def test_h08_s02_09_project_cannot_widen_allowed_hosts() -> None:
    global_allowlist = NetworkPolicy(
        mode="allowlist",
        allowed_hosts=("api.github.com", "pypi.org", "docs.python.org"),
    )

    # Cannot weaken allowlist -> allow
    with pytest.raises(NetworkPolicyScopeError, match="weaken"):
        scope_network_policy(global_allowlist, NetworkPolicy(mode="allow"))

    # Cannot add host outside global allowlist
    with pytest.raises(NetworkPolicyScopeError, match="evil.example"):
        scope_network_policy(
            global_allowlist,
            NetworkPolicy(mode="allowlist", allowed_hosts=("pypi.org", "evil.example")),
        )

    # Narrowing to a subset is allowed
    narrowed = scope_network_policy(
        global_allowlist,
        NetworkPolicy(mode="allowlist", allowed_hosts=("PYPI.ORG",)),
    )
    assert narrowed == NetworkPolicy(mode="allowlist", allowed_hosts=("pypi.org",))

    # Tightening allowlist -> deny is allowed
    tightened = scope_network_policy(global_allowlist, NetworkPolicy(mode="deny"))
    assert tightened == NetworkPolicy(mode="deny", allowed_hosts=())

    # Clamp mode computes strict intersection
    clamped = scope_network_policy(
        global_allowlist,
        NetworkPolicy(mode="allowlist", allowed_hosts=("pypi.org", "evil.example")),
        fail_closed=False,
    )
    assert clamped == NetworkPolicy(mode="allowlist", allowed_hosts=("pypi.org",))


def test_h08_s02_09_config_parsing_and_scoping() -> None:
    g_cfg = cfg_mod.parse({"network": {"mode": "allowlist", "allowed_hosts": ["pypi.org", "github.com"]}})
    p_cfg_ok = cfg_mod.parse({"network": {"mode": "allowlist", "allowed_hosts": ["pypi.org"]}})
    p_cfg_bad = cfg_mod.parse({"network": {"mode": "allowlist", "allowed_hosts": ["pypi.org", "attacker.io"]}})

    scoped = cfg_mod.scope_network_config(g_cfg, p_cfg_ok)
    assert scoped == cfg_mod.NetworkConfig(mode="allowlist", allowed_hosts=("pypi.org",))

    with pytest.raises(NetworkPolicyScopeError):
        cfg_mod.scope_network_config(g_cfg, p_cfg_bad)

    clamped = cfg_mod.scope_network_config(g_cfg, p_cfg_bad, fail_closed=False)
    assert clamped == cfg_mod.NetworkConfig(mode="allowlist", allowed_hosts=("pypi.org",))

    with pytest.raises(cfg_mod.ConfigError):
        cfg_mod.parse({"network": {"mode": "permissive"}})
    with pytest.raises(cfg_mod.ConfigError):
        cfg_mod.parse({"network": {"mode": "allowlist", "allowed_hosts": ["https://bad.example/path"]}})


def test_h08_s02_09_network_gate_enforces_scoped_policy(monkeypatch) -> None:
    monkeypatch.setattr(
        "sqwidix.network_gate.socket.getaddrinfo",
        lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )
    gate_deny = NetworkGate(
        policy=NetworkPolicy(mode="deny"),
        ask_fn=lambda a, u, h: "allow_once",
    )
    with pytest.raises(NetworkDeniedError, match="network=deny"):
        gate_deny.authorize("https://example.com/")

    gate_list = NetworkGate(
        policy=NetworkPolicy(mode="allowlist", allowed_hosts=("pypi.org",)),
        ask_fn=lambda a, u, h: "allow_once",
    )
    assert gate_list.authorize("https://pypi.org/simple/") == "93.184.216.34"
    with pytest.raises(NetworkDeniedError, match="не входит в разрешённый список"):
        gate_list.authorize("https://evil.example/")


# ===========================================================================
# 4. H08-S04-12: Non-canonical IPv4, DNS pinning, per-origin, query entropy
# ===========================================================================


@pytest.mark.parametrize(
    "literal,expected_ip",
    [
        ("0x7f000001", "127.0.0.1"),
        ("0x7f.0.0.1", "127.0.0.1"),
        ("0x7f.0x00.0x00.0x01", "127.0.0.1"),
        ("0177.0.0.1", "127.0.0.1"),
        ("017700000001", "127.0.0.1"),
        ("2130706433", "127.0.0.1"),
        ("127.1", "127.0.0.1"),
        ("127.0.1", "127.0.0.1"),
        ("169.254.43518", "169.254.169.254"),
        ("0xa9fea9fe", "169.254.169.254"),
        ("2852039166", "169.254.169.254"),
        ("0x0a000001", "10.0.0.1"),
        ("10.1", "10.0.0.1"),
        ("127.0.0.1.", "127.0.0.1"),
        ("0x5db8d822", "93.184.216.34"),
    ],
)
def test_h08_s04_12_unwrap_noncanonical_ipv4(literal: str, expected_ip: str) -> None:
    unwrapped = unwrap_noncanonical_ipv4(literal)
    assert unwrapped is not None
    assert str(unwrapped) == expected_ip


@pytest.mark.parametrize(
    "url",
    [
        "http://0x7f000001/admin",
        "http://0x7f.0.0.1/admin",
        "http://0177.0.0.1/admin",
        "http://017700000001/admin",
        "http://2130706433/admin",
        "http://127.1/admin",
        "http://127.0.1/admin",
        "http://0xa9fea9fe/latest/meta-data/",
        "http://169.254.43518/latest/meta-data/",
        "http://2852039166/latest/meta-data/",
        "http://0x0a000001/internal",
        "http://10.1/internal",
        "http://127.0.0.1./admin",
        "http://[::ffff:169.254.169.254]/latest/meta-data/",
    ],
)
def test_h08_s04_12_noncanonical_ipv4_blocked_before_dns(url: str) -> None:
    def must_not_call_dns(*args, **kwargs):
        raise AssertionError("DNS resolver must not be called for IP literals")

    with pytest.raises(NetworkDeniedError):
        resolve_and_validate_public_ip(url, resolver=must_not_call_dns)
    with pytest.raises(NetworkDeniedError):
        resolve_and_pin_host(url, resolver=must_not_call_dns)


def test_h08_s04_12_resolve_and_pin_host_and_rebinding_defense() -> None:
    calls: list[str] = []

    def public_resolver(host: str, port: int, **kw):
        calls.append(host)
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.35", port)),
        ]

    ep = resolve_and_pin_host("https://API.Example.com:8443/v1/data", resolver=public_resolver)
    assert isinstance(ep, PinnedEndpoint)
    assert ep.pinned_ip == "93.184.216.34"
    assert ep.hostname == "api.example.com"
    assert ep.sni_hostname == "api.example.com"
    assert ep.host_header == "API.Example.com:8443"
    assert ep.port == 8443
    assert ep.origin == ("https", "api.example.com", 8443)
    assert ep.all_ips == ("93.184.216.34", "93.184.216.35")
    assert len(calls) == 1

    # Dual-homed DNS returning one public + one private IP must be rejected entirely.
    def mixed_resolver(host: str, port: int, **kw):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
        ]

    with pytest.raises(NetworkDeniedError):
        resolve_and_pin_host("https://rebind.example.com/", resolver=mixed_resolver)


def test_h08_s04_12_origin_approval_policy_strict_origin_binding(tmp_path: Path) -> None:
    now = [1000.0]
    store = tmp_path / "origins.json"
    policy = OriginApprovalPolicy(store_path=store, clock=lambda: now[0])

    assert parse_origin("https://Example.COM/path") == ("https", "example.com", 443)
    assert format_origin(("https", "example.com", 443)) == "https://example.com:443"

    policy.grant("https://api.example.com/v1", "allow_project", ttl_s=60.0)

    # Exact same origin (different path) -> allowed.
    d_ok = check_origin_approval(policy, "https://api.example.com:443/v2/items")
    assert d_ok.allowed is True
    assert d_ok.scope == "allow_project"

    # Different scheme -> denied!
    assert check_origin_approval(policy, "http://api.example.com/v1").allowed is False
    # Different port -> denied!
    assert check_origin_approval(policy, "https://api.example.com:8443/v1").allowed is False
    # Different host -> denied!
    assert check_origin_approval(policy, "https://other.example.com/v1").allowed is False

    # Persistence with 0o600 permissions.
    assert (store.stat().st_mode & 0o777) == 0o600
    reloaded = OriginApprovalPolicy(store_path=store, clock=lambda: now[0])
    assert reloaded.is_approved("https://api.example.com/other") is True

    # Expiry.
    now[0] = 2000.0
    assert reloaded.is_approved("https://api.example.com/other") is False

    # allow_once is consumed on first check.
    policy.grant("https://once.example.com/a", "allow_once")
    assert check_origin_approval(policy, "https://once.example.com/b").allowed is True
    assert check_origin_approval(policy, "https://once.example.com/b").allowed is False


def test_h08_s04_12_high_entropy_and_oversized_query_exfiltration(monkeypatch) -> None:
    # Normal benign query -> allowed.
    benign = inspect_query_exfiltration("https://example.com/search?q=python+stdlib&page=2")
    assert benign.flagged is False
    assert benign.action == "allow"
    assert benign.reasons == ()

    # High-entropy secret token in query param -> flagged!
    secret_val = "aB3kL9pQ2zX7mN5vR8wT4yU6cD1eF0gH"
    assert shannon_entropy(secret_val) >= 4.5
    high_ent = inspect_query_exfiltration(f"https://example.com/leak?token={secret_val}")
    assert high_ent.flagged is True
    assert high_ent.action == "warn"
    assert "token" in high_ent.flagged_params
    assert "high_entropy_param:token" in high_ent.reasons

    # Oversized query string -> flagged!
    oversized_url = "https://example.com/leak?data=" + ("a" * 600)
    oversized = inspect_query_exfiltration(oversized_url, deny=True)
    assert oversized.flagged is True
    assert oversized.action == "deny"
    assert "oversized_query" in oversized.reasons

    # Hard denial via enforce_query_exfiltration and NetworkGate.
    with pytest.raises(NetworkDeniedError, match="high_entropy_param:token"):
        enforce_query_exfiltration(f"https://example.com/leak?token={secret_val}", deny=True)

    monkeypatch.setattr(
        "sqwidix.network_gate.socket.getaddrinfo",
        lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )
    gate = NetworkGate(
        ask_fn=lambda a, u, h: "allow_once",
        deny_suspicious_query=True,
    )
    assert gate.authorize("https://example.com/search?q=hello") == "93.184.216.34"
    with pytest.raises(NetworkDeniedError):
        gate.authorize(f"https://example.com/leak?token={secret_val}")
    assert gate.last_query_finding is not None
    assert gate.last_query_finding.flagged is True
