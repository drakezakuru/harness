"""`python -m swarmdeck.hostctl run|once|network|verify` — служба проверяющего хоста (запуск от root).

Переменные: `SWARMDECK_HOSTCTL_SOCKET` (путь к hostctl.sock), `SWARMDECK_HOSTCTL_STATE_DIR`, `SWARMDECK_HOSTCTL_DATA_DIR`
(где измеряется диск), `SWARMDECK_HOSTCTL_PROBE_IMAGE` (образ пробы, закреплённый по дайджесту)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

from swarmdeck.hostctl.daemon import Channel, Hostctl, State
from swarmdeck.hostctl.firewall import ensure_rules
from swarmdeck.hostctl.network import ensure_network
from swarmdeck.hostctl.runner import run_command
from swarmdeck.hostctl.verify import verify


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default or "").strip()
    if not value:
        raise SystemExit(f"{name} не задан")
    return value


async def serve_sandboxes() -> None:
    """Служба песочниц в этом же процессе: образы и корень рабочих каталогов — из окружения, сеть — сеть агентов."""
    import uvicorn

    from swarmdeck.hostctl.sandbox_service import (
        HostctlDockerCli,
        SandboxPolicy,
        bind_group_socket,
        build_sandbox_app,
    )

    images = frozenset(item.strip() for item in _env("SWARMDECK_HOSTCTL_SANDBOX_IMAGES").split(",") if item.strip())
    sandbox_runtime = os.environ.get("SWARMDECK_HOSTCTL_SANDBOX_RUNTIME", "").strip()  # необязательно: пусто — обычный runc
    policy = SandboxPolicy(
        images=images, workroot=Path(_env("SWARMDECK_HOSTCTL_SANDBOX_WORKROOT")), sandbox_runtime=sandbox_runtime,
    )
    sock = bind_group_socket(Path(_env("SWARMDECK_HOSTCTL_SANDBOX_SOCKET")), _env("SWARMDECK_HOSTCTL_SANDBOX_GROUP", "swarmdeck"))
    server = uvicorn.Server(uvicorn.Config(build_sandbox_app(HostctlDockerCli(sandbox_runtime), policy), log_config=None, lifespan="off", access_log=False))
    await server.serve(sockets=[sock])


async def _main(command: str) -> int:
    if command == "network":
        await ensure_network(run_command)
        await ensure_rules(run_command)
        print("сеть агентов и правила брандмауэра на месте")
        return 0
    image = _env("SWARMDECK_HOSTCTL_PROBE_IMAGE")
    if command == "verify":
        await ensure_network(run_command)
        await ensure_rules(run_command)
        result = await verify(run_command, image)
        print(f"ipv4={result.ipv4} ipv6={result.ipv6}")
        for item in result.flow_results:
            print(f"  {item['flow_id']}: {item['result']}")
        for text in result.limitations:
            print(f"  ! {text}")
        return 0 if result.ipv4 == "verified" and result.ipv6 != "failed" else 1
    channel = Channel(_env("SWARMDECK_HOSTCTL_SOCKET"))
    extra = [serve_sandboxes()] if os.environ.get("SWARMDECK_HOSTCTL_SANDBOX_SOCKET", "").strip() else []
    host = Hostctl(
        channel, image=image, data_dir=_env("SWARMDECK_HOSTCTL_DATA_DIR", "/srv/swarmdeck/data"),
        state=State(Path(_env("SWARMDECK_HOSTCTL_STATE_DIR", "/var/lib/swarmdeck-hostctl"))),
    )
    try:
        if command == "once":
            print(await host.tick())
            return 0
        await asyncio.gather(host.run_forever(), *extra)
        return 0
    finally:
        await channel.aclose()


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m swarmdeck.hostctl", description=__doc__.split("\n")[0])
    parser.add_argument("command", choices=("run", "once", "network", "verify"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return asyncio.run(_main(args.command))


if __name__ == "__main__":
    sys.exit(main())
