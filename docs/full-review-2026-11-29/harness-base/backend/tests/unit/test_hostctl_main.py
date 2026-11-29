"""CLI hostctl: разбор команд, окружение и коды выхода — с подменой docker/iptables/служб."""

import sys

import pytest

from swarmdeck.hostctl import __main__ as cli
from swarmdeck.hostctl.verify import Verification


def test_env_returns_stripped_value_default_or_exits(monkeypatch):
    monkeypatch.setenv("HC_X", "  v ")
    monkeypatch.delenv("HC_Y", raising=False)
    assert cli._env("HC_X") == "v"
    assert cli._env("HC_Y", "d") == "d"
    with pytest.raises(SystemExit) as info:
        cli._env("HC_Y")
    assert "HC_Y не задан" in str(info.value)
    monkeypatch.setenv("HC_Y", "   ")
    with pytest.raises(SystemExit):
        cli._env("HC_Y")


@pytest.fixture
def host_calls(monkeypatch):
    calls = []

    async def network(run):
        calls.append("network")

    async def rules(run):
        calls.append("rules")

    monkeypatch.setattr(cli, "ensure_network", network)
    monkeypatch.setattr(cli, "ensure_rules", rules)
    return calls


async def test_network_command_sets_up_network_and_firewall(host_calls, capsys):
    assert await cli._main("network") == 0
    assert host_calls == ["network", "rules"]
    assert "на месте" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("ipv4", "ipv6", "code"),
    [("verified", "verified", 0), ("verified", "unknown", 0), ("verified", "failed", 1), ("failed", "verified", 1)],
)
async def test_verify_command_exit_code_and_output(monkeypatch, host_calls, capsys, ipv4, ipv6, code):
    monkeypatch.setenv("SWARMDECK_HOSTCTL_PROBE_IMAGE", "img@sha256:0")

    async def fake_verify(run, image):
        assert image == "img@sha256:0"
        return Verification(ipv4=ipv4, ipv6=ipv6, flow_results=[{"flow_id": "f1", "result": "ok"}], limitations=["огр"])

    monkeypatch.setattr(cli, "verify", fake_verify)
    assert await cli._main("verify") == code
    out = capsys.readouterr().out
    assert f"ipv4={ipv4} ipv6={ipv6}" in out and "f1: ok" in out and "! огр" in out
    assert host_calls == ["network", "rules"]


async def test_probe_image_is_required_for_non_network_commands(monkeypatch):
    monkeypatch.delenv("SWARMDECK_HOSTCTL_PROBE_IMAGE", raising=False)
    with pytest.raises(SystemExit):
        await cli._main("once")


class FakeChannel:
    closed = False

    def __init__(self, path):
        self.path = path

    async def aclose(self):
        FakeChannel.closed = True


class FakeHost:
    instances = []

    def __init__(self, channel, *, image, data_dir, state):
        self.channel, self.image, self.data_dir = channel, image, data_dir
        self.ran = False
        FakeHost.instances.append(self)

    async def tick(self):
        return "тик"

    async def run_forever(self):
        self.ran = True


@pytest.fixture
def fake_host(monkeypatch, tmp_path):
    FakeChannel.closed = False
    FakeHost.instances = []
    monkeypatch.setattr(cli, "Channel", FakeChannel)
    monkeypatch.setattr(cli, "Hostctl", FakeHost)
    monkeypatch.setenv("SWARMDECK_HOSTCTL_PROBE_IMAGE", "img")
    monkeypatch.setenv("SWARMDECK_HOSTCTL_SOCKET", "/s.sock")
    monkeypatch.setenv("SWARMDECK_HOSTCTL_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("SWARMDECK_HOSTCTL_SANDBOX_SOCKET", raising=False)


async def test_once_prints_tick_and_closes_channel(fake_host, capsys):
    assert await cli._main("once") == 0
    assert "тик" in capsys.readouterr().out
    assert FakeChannel.closed and FakeHost.instances[0].data_dir == "/srv/swarmdeck/data"


async def test_run_starts_loop_and_optional_sandbox_service(fake_host, monkeypatch):
    served = []

    async def fake_serve():
        served.append(True)

    monkeypatch.setattr(cli, "serve_sandboxes", fake_serve)
    assert await cli._main("run") == 0
    assert FakeHost.instances[0].ran and served == [] and FakeChannel.closed
    monkeypatch.setenv("SWARMDECK_HOSTCTL_SANDBOX_SOCKET", "/sb.sock")
    assert await cli._main("run") == 0
    assert served == [True]


def test_main_parses_command_and_rejects_unknown(monkeypatch):
    seen = []

    async def fake_main(command):
        seen.append(command)
        return 7

    monkeypatch.setattr(cli, "_main", fake_main)
    monkeypatch.setattr(sys, "argv", ["hostctl", "network"])
    assert cli.main() == 7 and seen == ["network"]
    monkeypatch.setattr(sys, "argv", ["hostctl", "bogus"])
    with pytest.raises(SystemExit):
        cli.main()


async def test_serve_sandboxes_requires_images_env(monkeypatch):
    monkeypatch.delenv("SWARMDECK_HOSTCTL_SANDBOX_IMAGES", raising=False)
    with pytest.raises(SystemExit):
        await cli.serve_sandboxes()
