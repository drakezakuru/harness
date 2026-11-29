"""Служба песочниц хоста: единственное место, где запускается Docker для агентов (от root, в процессе hostctl).

Принимает спецификацию от swarmdeck по Unix-сокету, сверяет с политикой хоста и только потом передаёт `DockerCli`
(он повторно прогоняет guard B44). Образ — только из списка дайджестов, сеть — только сеть агентов, рабочие каталоги —
только под корнем рабочих каталогов. Всё прочее — 403."""

from __future__ import annotations

import logging
import os
import re
import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from dontdo.guards.base import GuardViolation
from swarmdeck.hostctl.policy import NETWORK, validate_sandbox_runtime
from swarmdeck.runtime.containers import (
    ContainerCommandTimeout,
    ContainerRuntime,
    ContainerRuntimeError,
    DockerCli,
)
from swarmdeck.runtime.remote_runtime import spec_from_json

log = logging.getLogger("swarmdeck.hostctl.sandbox")
MAX_BODY = 64 * 1024
LABEL = "swarmdeck.run_id"
_ID = re.compile(r"[0-9a-f]{12,64}")
_LABEL = re.compile(r"swarmdeck\.run_id(=[0-9a-f-]{36})?")


@dataclass(frozen=True)
class SandboxPolicy:
    images: frozenset[str]
    workroot: Path
    network: str = NETWORK
    sandbox_runtime: str = ""

    def __post_init__(self) -> None:
        validate_sandbox_runtime(self.sandbox_runtime)


class HostctlDockerCli(DockerCli):
    """Добавляет выбранный hostctl runtime только команде запуска контейнера."""

    def __init__(self, sandbox_runtime: str = "") -> None:
        super().__init__()
        self.sandbox_runtime = validate_sandbox_runtime(sandbox_runtime)

    async def _call(self, *args: str, **kwargs: Any) -> tuple[int, bytes, bytes]:
        if args and args[0] == "run" and self.sandbox_runtime:
            args = (args[0], "--runtime", self.sandbox_runtime, *args[1:])
        return await super()._call(*args, **kwargs)


def _deny() -> JSONResponse:
    return JSONResponse({"error": "forbidden"}, status_code=403)


def build_sandbox_app(runtime: ContainerRuntime, policy: SandboxPolicy) -> Starlette:
    def checked_ref(body: dict[str, Any]) -> str | None:
        ref = body.get("ref")
        return ref if isinstance(ref, str) else None

    async def is_agent_container(ref: str) -> bool:
        """Служба работает от root: трогать она может только контейнеры агентов (метка `swarmdeck.run_id`). Чужой контейнер хоста
        для приложения выглядит отсутствующим, а не запрещённым: так не выдаётся даже факт его существования."""
        if _ID.fullmatch(ref) is None:
            return False  # имена и короткие префиксы не принимаются: Docker мог бы сопоставить их другому контейнеру
        return any(ref.startswith(item.physical_ref) or item.physical_ref.startswith(ref) for item in await runtime.list_by_label(LABEL))

    async def guarded(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
        raw = await request.body()
        if len(raw) > MAX_BODY:
            return None, JSONResponse({"error": "too_large"}, status_code=413)
        try:
            body = await request.json()
        except ValueError:
            return None, JSONResponse({"error": "bad_json"}, status_code=422)
        if not isinstance(body, dict):
            return None, JSONResponse({"error": "bad_json"}, status_code=422)
        return body, None

    async def call(action) -> JSONResponse:
        try:
            return JSONResponse(await action())
        except ContainerCommandTimeout:
            return JSONResponse({"error": "timeout"}, status_code=504)
        except (ContainerRuntimeError, GuardViolation, ValueError) as exc:
            log.warning("песочницы: отказ (%s)", type(exc).__name__)
            return JSONResponse({"error": "refused"}, status_code=502)

    async def start(request: Request) -> JSONResponse:
        body, failure = await guarded(request)
        if failure is not None or body is None:
            return failure  # type: ignore[return-value]
        try:
            spec = spec_from_json(body.get("spec"))
        except ValueError:
            return JSONResponse({"error": "bad_spec"}, status_code=422)
        if (
            spec.image_digest not in policy.images or spec.network != policy.network
            or tuple(spec.internal_networks) != (policy.network,) or spec.workroot != policy.workroot
        ):
            return _deny()
        return await call(lambda: _start(spec))

    async def _start(spec) -> dict[str, Any]:
        return {"ref": await runtime.start(spec)}

    async def inspect(request: Request) -> JSONResponse:
        body, failure = await guarded(request)
        if failure is not None or body is None:
            return failure  # type: ignore[return-value]
        ref = checked_ref(body)
        if ref is None:
            return JSONResponse({"error": "bad_request"}, status_code=422)

        async def act() -> dict[str, Any]:
            if not await is_agent_container(ref):
                return {"status": "missing", "exit_code": None}
            state = await runtime.inspect(ref)
            return {"status": state.status, "exit_code": state.exit_code}

        return await call(act)

    async def kill(request: Request) -> JSONResponse:
        body, failure = await guarded(request)
        ref = checked_ref(body or {})
        if failure is not None or ref is None:
            return failure or JSONResponse({"error": "bad_request"}, status_code=422)

        async def act() -> dict[str, Any]:
            return {"ok": await runtime.kill(ref) if await is_agent_container(ref) else True}

        return await call(act)

    async def remove(request: Request) -> JSONResponse:
        body, failure = await guarded(request)
        ref = checked_ref(body or {})
        if failure is not None or ref is None:
            return failure or JSONResponse({"error": "bad_request"}, status_code=422)

        async def act() -> dict[str, Any]:
            return {"ok": await runtime.remove(ref) if await is_agent_container(ref) else True}

        return await call(act)

    async def list_containers(request: Request) -> JSONResponse:
        body, failure = await guarded(request)
        if failure is not None or body is None:
            return failure  # type: ignore[return-value]
        label = body.get("label")
        if not isinstance(label, str) or _LABEL.fullmatch(label) is None:
            return _deny()  # инвентарь — только контейнеры агентов (с конкретным запуском или все); чужие контейнеры хоста не перечисляются

        async def act() -> dict[str, Any]:
            return {"containers": [{"ref": item.physical_ref, "run_id": item.run_id} for item in await runtime.list_by_label(label)]}

        return await call(act)

    async def logs(request: Request) -> JSONResponse:
        body, failure = await guarded(request)
        ref = checked_ref(body or {})
        limit = (body or {}).get("max_bytes")
        if failure is not None or ref is None or isinstance(limit, bool) or not isinstance(limit, int) or not 0 <= limit <= 64 * 1024:
            return failure or JSONResponse({"error": "bad_request"}, status_code=422)

        async def act() -> dict[str, Any]:
            return {"text": await runtime.logs_tail(ref, limit) if await is_agent_container(ref) else ""}

        return await call(act)

    return Starlette(routes=[
        Route("/start", start, methods=["POST"]), Route("/inspect", inspect, methods=["POST"]),
        Route("/kill", kill, methods=["POST"]), Route("/remove", remove, methods=["POST"]),
        Route("/list", list_containers, methods=["POST"]), Route("/logs", logs, methods=["POST"]),
    ])


def bind_group_socket(path: Path, group: str) -> socket.socket:
    """Сокет 0660 с группой службы swarmdeck: root создаёт и отдаёт доступ только этой группе."""
    import grp

    if path.is_socket():
        path.unlink()
    elif path.exists():
        raise FileExistsError(f"{path} существует и не сокет")
    old = os.umask(0o117)
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(path))
    finally:
        os.umask(old)
    os.chown(path, 0, grp.getgrnam(group).gr_gid)
    sock.setblocking(False)
    return sock
