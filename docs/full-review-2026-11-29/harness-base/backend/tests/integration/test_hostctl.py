"""hostctl против настоящей служебной поверхности и БД; docker и iptables подменены моделью хоста."""

import asyncio
import json

import httpx
import pytest

from swarmdeck.api.service_channel import build_service_app
from swarmdeck.core.db import transaction
from swarmdeck.hostctl import firewall
from swarmdeck.hostctl.daemon import Channel, Hostctl, State, pool_caps
from swarmdeck.hostctl.network import network_problems
from swarmdeck.hostctl.policy import BRIDGE, CHAIN, GATEWAY, NETWORK, PROBES, RELAY_PORT, SUBNET
from swarmdeck.hostctl.runner import RunResult
from swarmdeck.hostctl.verify import judge, parse_output
from swarmdeck.services import readiness
from swarmdeck.testing.hosts import FREE

pytestmark = pytest.mark.pg

GOOD_NETWORK = {
    "Name": NETWORK, "Driver": "bridge", "Internal": True, "EnableIPv6": False,
    "IPAM": {"Config": [{"Subnet": SUBNET, "Gateway": GATEWAY}]},
    "Options": {"com.docker.network.bridge.name": BRIDGE, "com.docker.network.bridge.enable_icc": "false"},
}


class FakeHost:
    """Модель хоста: сеть Docker, цепочки iptables и результат пробы (`leaks` — потоки, которые «протекают»)."""

    def __init__(self):
        self.network = dict(GOOD_NETWORK)
        self.chains: dict[str, list[str]] = {}
        self.jumps: set[str] = set()
        self.input_rules: dict[str, list[str]] = {}
        self.fail_tools: set[str] = set()
        self.leaks: set[str] = set()
        self.relay_up = True
        self.docker_down = False
        self.calls: list[list[str]] = []

    async def __call__(self, argv, limit):
        argv = list(argv)
        self.calls.append(argv)
        tool = argv[0]
        if tool == "docker":
            return self._docker(argv)
        if tool in ("iptables", "ip6tables"):
            return self._iptables(tool, argv[1:])
        return RunResult(127, "")

    def _docker(self, argv):
        if self.docker_down:
            return RunResult(1, "", "Cannot connect to the Docker daemon")
        if argv[1:3] == ["network", "inspect"]:
            return RunResult(0, json.dumps(self.network)) if self.network is not None else RunResult(1, "")
        if argv[1:3] == ["network", "create"]:
            self.network = dict(GOOD_NETWORK)
            return RunResult(0, "id")
        if argv[1] == "info":
            return RunResult(0, "iptables")
        if argv[1] == "run":
            lines = []
            for probe in PROBES:
                connected = (probe.flow.flow_id == "sandbox-relay" and self.relay_up) or probe.flow.flow_id in self.leaks
                lines.append(f"{probe.flow.flow_id} {'CONNECTED' if connected else 'BLOCKED'}")
            lines.append("V6GLOBAL 0")
            return RunResult(0, "\n".join(lines))
        return RunResult(0, "")

    def _iptables(self, tool, args):
        if tool in self.fail_tools and args[0] in ("-A", "-I", "-F", "-N"):
            return RunResult(4, "", "Permission denied")
        key = lambda chain: f"{tool}:{chain}"  # noqa: E731
        jump = ["-i", BRIDGE, "-j", CHAIN]
        inp = self.input_rules.setdefault(tool, [])
        if args[0] == "-S" and args[1] == "INPUT":
            return RunResult(0, "-P INPUT ACCEPT\n" + "\n".join(inp))
        if args[0] == "-S" and args[1] == CHAIN:
            if key(CHAIN) not in self.chains:
                return RunResult(1, "")
            return RunResult(0, "\n".join([f"-N {CHAIN}", *self.chains[key(CHAIN)]]))
        if args[0] == "-N":
            self.chains.setdefault(key(args[1]), [])
            return RunResult(0, "")
        if args[0] == "-F":
            self.chains[key(args[1])] = []
            return RunResult(0, "")
        if args[0] == "-A":
            self.chains[key(args[1])].append(" ".join(args))
            return RunResult(0, "")
        if args[0] == "-C":
            return RunResult(0 if f"-A INPUT {' '.join(jump)}" in inp else 1, "")
        if args[0] == "-D":
            inp.remove(f"-A INPUT {' '.join(jump)}")
            return RunResult(0, "")
        if args[0] == "-I":
            inp.insert(0, f"-A INPUT {' '.join(jump)}")
            self.jumps.add(tool)
            return RunResult(0, "")
        return RunResult(1, "")


@pytest.fixture
async def world(sessionmaker, tmp_path):
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=build_service_app(sessionmaker, "hostctl")), base_url="http://t")
    host = FakeHost()

    async def sleep(_):
        return None

    daemon = Hostctl(Channel(client=client), image="probe@sha256:x", data_dir=str(tmp_path), state=State(tmp_path / "state"), run=host, measure_fn=lambda _: dict(FREE), sleep=sleep)
    yield daemon, host, client, sessionmaker
    await client.aclose()


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def test_a_clean_host_becomes_ready_and_opens_dispatch(world):
    daemon, host, client, sessionmaker = world
    assert await daemon.tick() == "ready"
    state = (await client.get("/internal/host/state")).json()
    assert state["dispatch_ready"] is True and state["profile_configured"] is True and state["readiness"]["valid"] is True
    assert state["environment"] == "vps" and state["context"]["docker_backend"] == "iptables"
    async with transaction(sessionmaker) as session:
        assert (await readiness.evaluate(session)).valid
    assert host.jumps == {"iptables", "ip6tables"}


async def test_second_tick_does_not_reverify_while_the_readiness_is_fresh(world):
    daemon, host, _, _ = world
    await daemon.tick()
    runs = sum(1 for call in host.calls if call[:2] == ["docker", "run"])
    assert await daemon.tick() == "ready"
    assert sum(1 for call in host.calls if call[:2] == ["docker", "run"]) == runs


async def test_a_leaking_flow_keeps_dispatch_closed(world):
    daemon, host, client, _ = world
    host.leaks = {"sandbox-host-ssh"}
    result = await daemon.tick()
    assert result.startswith("not_ready") and "flow_failed:sandbox-host-ssh" in result
    assert (await client.get("/internal/host/state")).json()["dispatch_ready"] is False


async def test_a_dead_relay_proves_nothing_about_the_denied_flows(world):
    daemon, host, client, _ = world
    host.relay_up = False
    assert (await daemon.tick()).startswith("not_ready")
    assert (await client.get("/internal/host/state")).json()["dispatch_ready"] is False


async def test_a_leak_found_later_closes_dispatch_again(world):
    daemon, host, client, _ = world
    assert await daemon.tick() == "ready"
    host.leaks = {"sandbox-internet"}
    host.network["Internal"] = False  # изменение политики → новый отпечаток, поколение, контекст и проба заново
    result = await daemon.tick()
    assert result.startswith("not_ready")
    assert (await client.get("/internal/host/state")).json()["dispatch_ready"] is False
    host.network["Internal"] = True
    host.leaks = set()
    assert await daemon.tick() == "ready"


async def test_the_network_generation_grows_only_when_the_policy_digest_changes(tmp_path):
    state = State(tmp_path)
    assert state.generation_for("sha256:a") == 1
    assert state.generation_for("sha256:a") == 1
    assert State(tmp_path).generation_for("sha256:b") == 2


def test_network_problems_name_every_deviation():
    assert network_problems(None)
    bad = {"internal": False, "ipv6": True, "driver": "bridge", "subnet": SUBNET, "gateway": GATEWAY, "bridge": BRIDGE, "icc": "true"}
    assert len(network_problems(bad)) == 3


def test_judge_distinguishes_blocked_connected_and_missing_evidence():
    seen = {probe.flow.flow_id: ("CONNECTED" if probe.flow.flow_id == "sandbox-relay" else "BLOCKED") for probe in PROBES}
    ok = judge(seen, 0, [])
    assert ok.ipv4 == "verified" and ok.ipv6 == "disabled_verified"
    assert judge({**seen, "sandbox-internet": "CONNECTED"}, 0, []).ipv4 == "failed"
    assert judge({k: v for k, v in seen.items() if k != "sandbox-api"}, 0, []).ipv4 == "failed"
    assert judge(seen, 1, []).ipv6 == "failed"
    assert judge(seen, None, []).ipv6 == "failed"


def test_probe_output_parser_ignores_noise():
    seen, v6 = parse_output("warning\nsandbox-relay CONNECTED\nsandbox-api BLOCKED\nV6GLOBAL 0\nsandbox-x MAYBE\n")
    assert seen == {"sandbox-relay": "CONNECTED", "sandbox-api": "BLOCKED"} and v6 == 0


def test_the_pool_is_capped_and_unmeasured_hosts_get_no_pool():
    caps = pool_caps(dict(FREE))
    assert caps is not None and caps["ram_bytes"] <= 3584 * 1024 * 1024
    assert pool_caps({**FREE, "pids_free": None}) is None


async def test_firewall_rules_are_idempotent_and_only_the_relay_port_is_open():
    host = FakeHost()
    first = await firewall.ensure_rules(host)
    mutations = len(host.calls)
    second = await firewall.ensure_rules(host)
    assert first == second
    assert any(f"--dport {RELAY_PORT} -j ACCEPT" in line for line in first if line.startswith("iptables"))
    assert not any("ACCEPT" in line for line in first if line.startswith("ip6tables"))
    assert all(line.split()[1:3] != ["-A", CHAIN] or "-j" in line for line in first)
    assert len(host.calls) - mutations < mutations  # повторный проход только читает: -F и -A не повторяются
    assert not any(call[1] in ("-F", "-A") for call in host.calls[mutations:])


async def test_a_failed_pass_closes_dispatch_instead_of_waiting_for_the_readiness_to_expire(world):
    daemon, host, client, _ = world
    assert await daemon.tick() == "ready"
    assert (await client.get("/internal/host/state")).json()["dispatch_ready"] is True
    host.docker_down = True
    host.network = None
    calls = []

    async def stop_after_first(_):
        calls.append(1)
        raise asyncio.CancelledError

    daemon._sleep = stop_after_first
    with pytest.raises(asyncio.CancelledError):
        await daemon.run_forever()
    assert (await client.get("/internal/host/state")).json()["dispatch_ready"] is False and calls == [1]


async def test_firewall_errors_and_a_misordered_input_chain_are_never_accepted_silently():
    broken = FakeHost()
    broken.fail_tools = {"iptables"}
    with pytest.raises(firewall.FirewallError):
        await firewall.ensure_rules(broken)

    crowded = FakeHost()
    await firewall.ensure_rules(crowded)
    crowded.input_rules["iptables"].insert(0, "-A INPUT -p tcp -j ACCEPT")  # разрешающее правило выше перехода
    await firewall.ensure_rules(crowded)
    assert crowded.input_rules["iptables"][0] == f"-A INPUT -i {BRIDGE} -j {CHAIN}"
    assert crowded.input_rules["iptables"].count(f"-A INPUT -i {BRIDGE} -j {CHAIN}") == 1


async def test_a_firewall_failure_keeps_the_host_not_ready(world):
    daemon, host, client, _ = world
    host.fail_tools = {"ip6tables"}
    with pytest.raises(firewall.FirewallError):
        await daemon.tick()
    assert (await client.get("/internal/host/state")).json()["dispatch_ready"] is False


def test_a_pool_is_never_promised_beyond_what_was_measured():
    assert pool_caps({**FREE, "ram_free_bytes": 100 * 1024 * 1024}) is None
    assert pool_caps({**FREE, "disk_free_bytes": 0}) is None
    assert pool_caps({**FREE, "inodes_free": 10}) is None
