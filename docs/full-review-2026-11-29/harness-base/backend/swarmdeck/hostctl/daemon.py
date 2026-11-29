"""Цикл hostctl: метрики → профиль пула → контекст хоста → пробы и отчёт → открытие/закрытие запуска.

Всё общение с swarmdeck — по Unix-сокету службы; состояние, которое надо помнить между запусками (поколение сети), хранится
в каталоге состояния (`policy.json`). Любой сбой пробы закрывает запуск: безопасное значение — «не готово»."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx

from swarmdeck.hostctl import firewall
from swarmdeck.hostctl.network import (
    ensure_network,
    firewall_backend,
    inspect_network,
    network_problems,
)
from swarmdeck.hostctl.policy import REQUIRED_FLOWS, policy_digest
from swarmdeck.hostctl.runner import Runner, run_command
from swarmdeck.hostctl.verify import Verification, verify
from swarmdeck.runtime.local_host import measure
from swarmdeck.services.readiness import flows_digest

log = logging.getLogger("swarmdeck.hostctl")
ENVIRONMENT = "vps"
READINESS_TTL_MS = 300_000
MIB = 1024 * 1024
GIB = 1024 * MIB
EXECUTOR = {"ram_bytes": 512 * MIB, "cpu_millicores": 1000, "pids": 256, "disk_bytes": 2 * GIB, "inodes": 20_000}
RENEW_FRACTION = 3  # проверка заново, когда до конца срока осталась треть


class HostctlError(Exception):
    pass


def pool_caps(free: dict[str, int | None]) -> dict[str, int] | None:
    """Пул агентов: до 3584 МиБ памяти (docs/ПЛАНЫ-ЧАСТЕЙ.md §01), остальное — доли свободного. Нет измерений или свободного меньше,
    чем нужно одному executor, — пула нет: обещать больше измеренного нельзя."""
    need = {"ram_free_bytes": EXECUTOR["ram_bytes"], "cpu_free_millicores": EXECUTOR["cpu_millicores"], "pids_free": EXECUTOR["pids"],
            "disk_free_bytes": EXECUTOR["disk_bytes"], "inodes_free": EXECUTOR["inodes"]}
    if any(free[key] is None or free[key] < minimum for key, minimum in need.items()):  # type: ignore[operator]
        return None
    return {
        "ram_bytes": max(EXECUTOR["ram_bytes"], min(3584 * MIB, free["ram_free_bytes"] * 6 // 10)),  # type: ignore[operator]
        "cpu_millicores": max(EXECUTOR["cpu_millicores"], min(3000, free["cpu_free_millicores"])),  # type: ignore[type-var]
        "pids": max(EXECUTOR["pids"], min(2048, free["pids_free"] // 2)),  # type: ignore[operator]
        "disk_bytes": max(EXECUTOR["disk_bytes"], min(20 * GIB, free["disk_free_bytes"] * 4 // 10)),  # type: ignore[operator]
        "inodes": max(EXECUTOR["inodes"], min(500_000, free["inodes_free"] // 4)),  # type: ignore[operator]
    }


class Channel:
    """Клиент канала службы. Тела ошибок не печатаются (только код)."""

    def __init__(self, socket_path: str | None = None, *, client: httpx.AsyncClient | None = None) -> None:
        self._client = client or httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=socket_path), base_url="http://hostctl", timeout=30)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def state(self) -> dict[str, Any]:
        response = await self._client.get("/internal/host/state")
        if response.status_code != 200:
            raise HostctlError(f"state: HTTP {response.status_code}")
        return response.json()

    async def command(self, path: str, payload: dict[str, Any], revision: str | None = None) -> dict[str, Any]:
        body = {"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": revision, "payload": payload}
        response = await self._client.post(path, json=body)
        if response.status_code != 200:
            code = (response.json().get("error") or {}).get("code") if response.headers.get("content-type", "").startswith("application/json") else None
            raise HostctlError(f"{path}: HTTP {response.status_code} {code}")
        return response.json()


def boot_id() -> str:
    try:
        return str(uuid.UUID(Path("/proc/sys/kernel/random/boot_id").read_text().strip()))
    except (OSError, ValueError):
        return str(uuid.UUID(int=0))


class State:
    """Поколение сети растёт при каждой смене отпечатка политики и переживает перезапуск hostctl."""

    def __init__(self, directory: Path) -> None:
        self._path = directory / "policy.json"

    def generation_for(self, digest: str) -> int:
        try:
            saved = json.loads(self._path.read_text())
        except (OSError, json.JSONDecodeError):
            saved = {"digest": None, "generation": 0}
        if saved.get("digest") != digest:
            saved = {"digest": digest, "generation": int(saved.get("generation", 0)) + 1}
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(saved))
            os.replace(tmp, self._path)
        return int(saved["generation"])


class Hostctl:
    def __init__(
        self, channel: Channel, *, image: str, data_dir: str, state: State, run: Runner = run_command,
        measure_fn: Callable[[str], dict[str, int | None]] = measure, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.channel, self.image, self.data_dir, self.state, self.run = channel, image, data_dir, state, run
        self._measure, self._sleep = measure_fn, sleep

    async def prepare(self) -> tuple[dict | None, list[str]]:
        """Сеть и правила брандмауэра; возвращает фактическую конфигурацию сети и правила для отпечатка политики."""
        await ensure_network(self.run)
        rules = await firewall.ensure_rules(self.run)
        return await inspect_network(self.run), rules

    async def tick(self) -> str:
        """Один проход. Возвращает краткое состояние для журнала: `ready`, `not_ready:<причины>` или `no_pool`."""
        free = self._measure(self.data_dir)
        await self.channel.command("/internal/resources/metrics", free)
        state = await self.channel.state()
        if not state["profile_configured"]:
            caps = pool_caps(free)
            if caps is None:
                return "no_pool"
            await self.channel.command("/internal/resources/profile", {"caps": caps, "executor": EXECUTOR}, state["resource_profile_revision"])
            state = await self.channel.state()
        config, rules = await self.prepare()
        problems = network_problems(config)
        digest = policy_digest(config or {}, rules)
        backend = await firewall_backend(self.run)
        wanted = {
            "environment": ENVIRONMENT, "boot_id": boot_id(), "network_generation": self.state.generation_for(digest),
            "policy_digest": digest, "docker_backend": backend, "readiness_ttl_ms": READINESS_TTL_MS,
            "required_flows": [flow.model_dump(mode="json") for flow in REQUIRED_FLOWS],
        }
        if self._context_differs(state, wanted):
            await self.channel.command("/internal/host/context", wanted, state["context_revision"])
            state = await self.channel.state()
        ready_state = state["readiness"]
        stale = not ready_state["valid"] or (ready_state["expires_in_ms"] or 0) < READINESS_TTL_MS // RENEW_FRACTION
        if stale or problems:
            result = await verify(self.run, self.image)
            await self.channel.command("/internal/host/readiness", self._report(state, wanted, result))
            state = await self.channel.state()
        valid = state["readiness"]["valid"] and not problems
        if valid and not state["dispatch_ready"]:
            await self.channel.command("/internal/host/dispatch", {"ready": True}, state["system_revision"])
        elif not valid and state["dispatch_ready"]:
            await self.channel.command("/internal/host/dispatch", {"ready": False}, state["system_revision"])
        return "ready" if valid else "not_ready:" + ",".join(state["readiness"]["reasons"] + problems)

    @staticmethod
    def _context_differs(state: dict[str, Any], wanted: dict[str, Any]) -> bool:
        context = state["context"]
        return (
            state["environment"] != wanted["environment"] or context["boot_id"] != wanted["boot_id"]
            or int(state["network_generation"]) != wanted["network_generation"] or context["policy_digest"] != wanted["policy_digest"]
            or context["docker_backend"] != wanted["docker_backend"] or context["readiness_ttl_ms"] != wanted["readiness_ttl_ms"]
            or context["flows_digest"] != flows_digest(wanted["required_flows"])
        )

    @staticmethod
    def _report(state: dict[str, Any], wanted: dict[str, Any], result: Verification) -> dict[str, Any]:
        return {
            "environment": wanted["environment"], "boot_id": wanted["boot_id"], "restore_epoch": state["restore_epoch"],
            "network_generation": str(wanted["network_generation"]), "policy_digest": wanted["policy_digest"],
            "docker_backend": wanted["docker_backend"], "resource_profile_revision": state["resource_profile_revision"],
            "ipv4": result.ipv4, "ipv6": result.ipv6, "flow_results": result.flow_results,
            "limitations": [text[:256] for text in result.limitations][:16],
        }

    async def _fail_closed(self) -> None:
        """Проход не удался (Docker недоступен, проба не запустилась…): запуск закрывается, не дожидаясь конца срока готовности."""
        try:
            state = await self.channel.state()
            if state["dispatch_ready"]:
                await self.channel.command("/internal/host/dispatch", {"ready": False}, state["system_revision"])
        except (HostctlError, httpx.HTTPError, OSError) as exc:
            log.error("hostctl: не удалось закрыть запуск после сбоя: %s", type(exc).__name__)

    async def run_forever(self, interval_s: float = 30.0) -> None:
        while True:
            try:
                log.info("hostctl: %s", await self.tick())
            except Exception as exc:  # noqa: BLE001 — любой сбой прохода означает «не готово», служба не падает
                log.error("hostctl: сбой прохода: %s", type(exc).__name__ if not isinstance(exc, HostctlError) else exc)
                await self._fail_closed()
            await self._sleep(interval_s)
