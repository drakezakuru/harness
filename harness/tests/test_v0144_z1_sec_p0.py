"""Regression checks for Z1 policy invariants; no real network traffic."""
import os
from pathlib import Path
from unittest import mock

import pytest

from harness.linux_sandbox import (
    ExecSandboxRunner,
    SandboxUnavailable,
    collect_credential_mask_args,
)
from harness.memory_mirror import MemoryMirror
from harness.network_gate import NetworkDeniedError, fetch_pinned_public_bytes
from harness.plugin_package import PluginPackageError, preflight_git_plugin_source


def test_bwrap_launcher_passes_a_live_seccomp_fd(tmp_path):
    def record(argv, **kwargs):
        (fd,) = kwargs["pass_fds"]
        assert os.fstat(fd).st_size > 0
        assert argv[argv.index("--seccomp") + 1] == str(fd)
        assert not any(argv[i:i + 3] == ["--ro-bind", "/", "/"] for i in range(len(argv)))
        return "launched"

    runner = ExecSandboxRunner(tmp_path, platform_name="linux", which=lambda _: "bwrap", command_runner=record)
    assert runner.run(["true"]) == "launched"
    with pytest.raises(SandboxUnavailable):
        ExecSandboxRunner(tmp_path, platform_name="linux", which=lambda _: None).preflight()


def test_credential_directory_mount_kind_matches_target(tmp_path):
    home, ws = tmp_path / "home", tmp_path / "workspace"
    home.mkdir()
    ws.mkdir()
    target = home / "private"
    target.mkdir()
    alias = home / ".ssh"
    alias.symlink_to(target, target_is_directory=True)
    assert collect_credential_mask_args(ws, home=home) == ["--tmpfs", str(alias)]


def test_memory_mirror_declines_link_and_does_not_touch_database(tmp_path):
    db = mock.Mock()
    link = tmp_path / "MEMORY.md"
    link.symlink_to(Path("another.md"))
    mirror = MemoryMirror(db, "unit", link)
    for op in (mirror.export, mirror.import_additive):
        with pytest.raises(ValueError, match="symbolic link"):
            op()
    assert db.add_fact.call_count == 0
    assert link.is_symlink()


def test_non_https_plugin_source_is_not_dispatched():
    with mock.patch("harness.plugin_package.subprocess.run") as run:
        with pytest.raises(PluginPackageError):
            preflight_git_plugin_source("ftp://example.invalid/plugin")
    run.assert_not_called()


@pytest.mark.parametrize("allow", [False, True])
def test_origin_change_has_no_forwarded_auth_and_checks_policy_first(allow):
    gate = mock.Mock()
    first, second = mock.Mock(), mock.Mock()
    redirect, ok = first.getresponse.return_value, second.getresponse.return_value
    redirect.status = 302
    redirect.getheader.return_value = "https://b.example.invalid/public"
    ok.status = 200
    ok.read.return_value = b"ok"
    origins = ["https://a.example.invalid/public", "https://b.example.invalid/public"]
    headers = {"Authorization": "test-marker", "Cookie": "test-marker", "Accept": "text/plain"}
    with mock.patch("harness.network_gate._PinnedHTTPSConnection", side_effect=[first, second]):
        if allow:
            assert fetch_pinned_public_bytes(origins[0], gate=gate, headers=headers) == (b"ok", origins[1])
            assert second.request.call_args.kwargs["headers"] == {
                "Host": "b.example.invalid", "User-Agent": "harness/0.1", "Accept": "text/plain",
            }
        else:
            with pytest.raises(NetworkDeniedError):
                fetch_pinned_public_bytes(origins[0], gate=gate, headers=headers, allow_cross_origin_redirect=False)
            gate.authorize.assert_called_once_with(origins[0], action="web_fetch")
            second.request.assert_not_called()
