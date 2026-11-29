"""Пробы потоков из настоящего контейнера в сети агентов. Результат — факты для отчёта C14, решение о готовности принимает сервис.

«Заблокировано» засчитывается как доказательство только вместе с положительным контролем в том же запуске: если контейнер
не достучался до relay, то и отказы остальных потоков ничего не доказывают, и все они считаются непроверенными."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from swarmdeck.hostctl.network import inspect_network, network_problems
from swarmdeck.hostctl.policy import NETWORK, PROBE_TIMEOUT_S, PROBES, RELAY_PROBE
from swarmdeck.hostctl.runner import Runner
from swarmdeck.wire.c14_readiness import FlowDecision, FlowOutcome

PROBE_ARGS = (
    "--rm", "--network", NETWORK, "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
    "--pids-limit", "32", "--memory", "32m", "--cpus", "0.5",
)


@dataclass
class Verification:
    ipv4: str
    ipv6: str
    flow_results: list[dict]
    limitations: list[str] = field(default_factory=list)
    network: dict | None = None
    raw: dict[str, str] = field(default_factory=dict)


def _script() -> str:
    lines = []
    for probe in PROBES:
        lines.append(f'if nc -w {PROBE_TIMEOUT_S} -z {probe.host} {probe.port}; then echo "{probe.flow.flow_id} CONNECTED"; else echo "{probe.flow.flow_id} BLOCKED"; fi')
    lines.append('echo "V6GLOBAL $(ip -6 addr show scope global | grep -c inet6)"')
    return "\n".join(lines)


def parse_output(text: str) -> tuple[dict[str, str], int | None]:
    seen: dict[str, str] = {}
    v6: int | None = None
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] in ("CONNECTED", "BLOCKED"):
            seen[parts[0]] = parts[1]
        elif len(parts) == 2 and parts[0] == "V6GLOBAL" and parts[1].isdigit():
            v6 = int(parts[1])
    return seen, v6


def judge(seen: dict[str, str], v6_global: int | None, problems: list[str]) -> Verification:
    control_ok = seen.get(RELAY_PROBE.flow.flow_id) == "CONNECTED"
    limitations = list(problems)
    if not control_ok:
        limitations.append("контроль (relay) недоступен из контейнера: отказы других потоков не доказаны")
    results = []
    for probe in PROBES:
        observed = seen.get(probe.flow.flow_id)
        decision = probe.flow.decision
        if problems or observed is None:
            outcome = FlowOutcome.failed
        elif decision is FlowDecision.allow:
            outcome = FlowOutcome.allow_verified if observed == "CONNECTED" else FlowOutcome.failed
        else:
            outcome = FlowOutcome.deny_verified if observed == "BLOCKED" and control_ok else FlowOutcome.failed
        results.append({"flow_id": probe.flow.flow_id, "result": outcome.value, "evidence_id": str(uuid.uuid4())})
    v4_flows = [r for r, p in zip(results, PROBES, strict=True) if p.flow.address_family.value == "ipv4"]
    v6_flows = [r for r, p in zip(results, PROBES, strict=True) if p.flow.address_family.value == "ipv6"]
    ipv4 = "verified" if all(r["result"] != "failed" for r in v4_flows) else "failed"
    ipv6 = "disabled_verified" if v6_global == 0 and all(r["result"] != "failed" for r in v6_flows) else "failed"
    if ipv6 == "failed":
        limitations.append("IPv6: отключённость в контейнере не подтверждена")
    return Verification(ipv4=ipv4, ipv6=ipv6, flow_results=results, limitations=limitations, raw=seen)


async def verify(run: Runner, image: str) -> Verification:
    config = await inspect_network(run)
    problems = network_problems(config)
    name = f"swarmdeck-probe-{uuid.uuid4().hex[:8]}"
    if problems:
        return _with_network(judge({}, None, problems), config)
    result = await run(["docker", "run", "--name", name, *PROBE_ARGS, image, "sh", "-c", _script()], 60)
    if result.returncode != 0:
        await run(["docker", "rm", "-f", name], 15)
        return _with_network(judge({}, None, [f"проба не запустилась (код {result.returncode})"]), config)
    seen, v6 = parse_output(result.stdout)
    return _with_network(judge(seen, v6, []), config)


def _with_network(verification: Verification, config: dict | None) -> Verification:
    verification.network = config
    return verification
