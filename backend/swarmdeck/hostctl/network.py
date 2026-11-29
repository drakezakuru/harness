"""Сеть агентов в Docker: создание, проверка фактической конфигурации, бэкенд межсетевого экрана."""

from __future__ import annotations

import json

from swarmdeck.hostctl.policy import BRIDGE, GATEWAY, NETWORK, NETWORK_OPTIONS, SUBNET
from swarmdeck.hostctl.runner import Runner


async def ensure_network(run: Runner) -> None:
    if (await run(["docker", "network", "inspect", NETWORK], 15)).returncode == 0:
        return
    argv = ["docker", "network", "create", "--driver", "bridge", "--internal", "--subnet", SUBNET, "--gateway", GATEWAY]
    for key, value in NETWORK_OPTIONS.items():
        argv += ["-o", f"{key}={value}"]
    result = await run([*argv, NETWORK], 30)
    if result.returncode != 0:
        raise RuntimeError(f"не удалось создать сеть {NETWORK}: {result.stderr.strip()[:200]}")


async def inspect_network(run: Runner) -> dict | None:
    """Существенные поля фактической конфигурации сети (то, на чём держится изоляция), либо None, если сети нет."""
    result = await run(["docker", "network", "inspect", NETWORK, "--format", "{{json .}}"], 15)
    if result.returncode != 0:
        return None
    try:
        raw = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    ipam = (raw.get("IPAM") or {}).get("Config") or [{}]
    options = raw.get("Options") or {}
    return {
        "internal": bool(raw.get("Internal")), "ipv6": bool(raw.get("EnableIPv6")), "driver": raw.get("Driver"),
        "subnet": ipam[0].get("Subnet"), "gateway": ipam[0].get("Gateway"),
        "bridge": options.get("com.docker.network.bridge.name"), "icc": options.get("com.docker.network.bridge.enable_icc"),
    }


def network_problems(config: dict | None) -> list[str]:
    if config is None:
        return ["сеть агентов не найдена"]
    expected = {"internal": True, "ipv6": False, "driver": "bridge", "subnet": SUBNET, "gateway": GATEWAY, "bridge": BRIDGE, "icc": "false"}
    return [f"сеть агентов: {key} = {config.get(key)!r}, ожидалось {value!r}" for key, value in expected.items() if config.get(key) != value]


async def firewall_backend(run: Runner) -> str:
    """`nftables`, если Docker ведёт правила через nftables; иначе `iptables`."""
    result = await run(["docker", "info", "--format", "{{.FirewallBackend.Driver}}"], 15)
    return "nftables" if result.returncode == 0 and result.stdout.strip().startswith("nftables") else "iptables"
