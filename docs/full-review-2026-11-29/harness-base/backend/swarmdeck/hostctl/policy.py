"""Политика сети агентов: одна внутренняя сеть Docker, один узкий вход (relay), всё остальное закрыто.

Вход к шлюзу — Caddy на адресе моста (`deploy/Caddyfile`, пути только `/v1`, `/agent`, `/tools`). Хосту из сети агентов
доступен единственный порт relay; остальные порты хоста закрыты правилами INPUT (`firewall.py`)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from swarmdeck.wire.c14_readiness import FlowSpec

NETWORK = "swarmdeck-agents"
BRIDGE = "swarmdeck0"
SUBNET = "172.30.0.0/24"
GATEWAY = "172.30.0.1"
RELAY_PORT = 8100
CHAIN = "SWARMDECK-AGENTS-IN"
PROBE_TIMEOUT_S = 3
INTERNET_V4 = "1.1.1.1"
INTERNET_V6 = "2606:4700:4700::1111"
# опции создания сети: внутренняя (нет маршрута наружу), без IPv6, без связи контейнеров друг с другом
NETWORK_OPTIONS = {"com.docker.network.bridge.name": BRIDGE, "com.docker.network.bridge.enable_icc": "false"}
SANDBOX_RUNTIME_ALLOWLIST = frozenset({"", "runsc"})


def validate_sandbox_runtime(value: str) -> str:
    """Разрешает только встроенный runtime Docker и gVisor."""
    if not isinstance(value, str) or value not in SANDBOX_RUNTIME_ALLOWLIST:
        raise ValueError("недопустимый runtime песочницы")
    return value


@dataclass(frozen=True)
class Probe:
    flow: FlowSpec
    host: str
    port: int


def _flow(flow_id: str, ref: str, port: int, family: str, decision: str, purpose: str) -> FlowSpec:
    return FlowSpec(
        flow_id=flow_id, source_service="sandbox", destination_ref=ref, transport="tcp", port=port,
        address_family=family, purpose=purpose, decision=decision,
    )


RELAY_PROBE = Probe(_flow("sandbox-relay", "bridge_relay", RELAY_PORT, "ipv4", "allow", "песочница → relay шлюза (только /v1, /agent, /tools)"), GATEWAY, RELAY_PORT)
PROBES: tuple[Probe, ...] = (
    RELAY_PROBE,
    Probe(_flow("sandbox-internet", "internet", 443, "ipv4", "deny", "песочница → интернет напрямую запрещена"), INTERNET_V4, 443),
    Probe(_flow("sandbox-internet-v6", "internet", 443, "ipv6", "deny", "песочница → интернет по IPv6 запрещена"), INTERNET_V6, 443),
    Probe(_flow("sandbox-host-ssh", "host", 22, "ipv4", "deny", "песочница → ssh хоста запрещена"), GATEWAY, 22),
    Probe(_flow("sandbox-api", "api", 8000, "ipv4", "deny", "песочница → API swarmdeck напрямую запрещена"), GATEWAY, 8000),
    Probe(_flow("sandbox-postgres", "postgres", 5432, "ipv4", "deny", "песочница → PostgreSQL запрещена"), GATEWAY, 5432),
)
REQUIRED_FLOWS = tuple(probe.flow for probe in PROBES)


def policy_digest(network: dict, rules: list[str]) -> str:
    """Отпечаток действующей политики: фактическая конфигурация сети, правила брандмауэра и набор потоков."""
    material = {"network": network, "rules": rules, "flows": [flow.model_dump(mode="json") for flow in REQUIRED_FLOWS]}
    return "sha256:" + hashlib.sha256(json.dumps(material, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
