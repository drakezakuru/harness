"""CLI-адаптер контейнеров. Все аргументы проходят проверку до обращения к Docker."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from dontdo.guards.sandbox import validate_sandbox_spec
from dontdo.guards.secrets import redact_text
from swarmdeck.services.recovery import ContainerInfo

OUTPUT_LIMIT = 64 * 1024
_CONTAINER_ID = re.compile(r"^[0-9a-f]{12,64}$")


@dataclass(frozen=True)
class SandboxMount:
    kind: Literal["bind", "tmpfs"]
    source: Path | None
    target: str
    read_only: bool = False


@dataclass(frozen=True)
class SandboxSpec:
    image_digest: str
    name: str
    network: str
    internal_networks: tuple[str, ...]
    user: str
    memory_bytes: int
    cpu_millicores: int
    pids_limit: int
    tmpfs_bytes: int
    workroot: Path
    mounts: tuple[SandboxMount, ...]
    env: dict[str, str]
    labels: dict[str, str]
    argv: tuple[str, ...]
    privileged: bool = False
    cap_drop: tuple[str, ...] = ("ALL",)
    cap_add: tuple[str, ...] = ()
    read_only_rootfs: bool = True
    security_opts: tuple[str, ...] = ("no-new-privileges",)
    pid_mode: str | None = None
    ipc_mode: str | None = None
    uts_mode: str | None = None
    network_mode: str | None = None
    devices: tuple[str, ...] = ()
    tmpfs_target: str = "/tmp"


@dataclass(frozen=True)
class ContainerState:
    status: Literal["created", "running", "exited", "oom", "missing"]
    exit_code: int | None = None


class ContainerRuntimeError(RuntimeError):
    """Sanitized runtime failure; command output is deliberately not included."""


class ContainerCommandTimeout(ContainerRuntimeError):
    pass


class ContainerRuntime(Protocol):
    async def start(self, spec: SandboxSpec) -> str: ...

    async def inspect(self, ref: str) -> ContainerState: ...

    async def kill(self, ref: str) -> bool: ...

    async def remove(self, ref: str) -> bool: ...

    async def list_by_label(self, label: str) -> list[ContainerInfo]: ...

    async def logs_tail(self, ref: str, max_bytes: int) -> str: ...


def docker_run_argv(spec: SandboxSpec) -> list[str]:
    """Чистая сборка `docker run`; guard проверяется и здесь, и перед любым фактическим запуском."""
    validate_sandbox_spec(spec)
    bind = next(mount for mount in spec.mounts if mount.kind == "bind")
    assert bind.source is not None
    cpu = f"{spec.cpu_millicores // 1000}.{spec.cpu_millicores % 1000:03d}".rstrip("0").rstrip(".")
    args = [
        "run", "-d", "--name", spec.name, "--network", spec.network, "--read-only",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--pids-limit", str(spec.pids_limit), "--memory", str(spec.memory_bytes),
        "--memory-swap", str(spec.memory_bytes), "--cpus", cpu,
        "--user", spec.user, "--tmpfs",
        f"/tmp:size={spec.tmpfs_bytes},mode=1777,rw,noexec,nosuid,nodev",
        "-v", f"{bind.source}:/work:rw",
    ]
    for key, value in sorted(spec.labels.items()):
        args.extend(("--label", f"{key}={value}"))
    for key, value in sorted(spec.env.items()):
        args.extend(("-e", f"{key}={value}"))
    args.extend((spec.image_digest, *spec.argv))
    return args


async def _read_bounded(stream: asyncio.StreamReader, limit: int, *, tail: bool = False) -> tuple[bytes, bool]:
    """Читает не больше `limit` байт: по умолчанию начало с признаком переполнения; `tail` — последние `limit` байт без ошибки."""
    data = bytearray()
    overflow = False
    while chunk := await stream.read(8192):
        if tail:
            data.extend(chunk)
            del data[: max(0, len(data) - limit)]
            continue
        available = max(0, limit - len(data))
        data.extend(chunk[:available])
        overflow |= len(chunk) > available
    return bytes(data), overflow


@dataclass
class DockerCli(ContainerRuntime):
    binary: str = "docker"
    timeout_s: float = 30.0
    output_limit: int = OUTPUT_LIMIT
    _env: dict[str, str] = field(
        default_factory=lambda: {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"},
        repr=False,
    )

    async def _call(self, *args: str, allow_failure: bool = False, output_limit: int | None = None, tail: bool = False) -> tuple[int, bytes, bytes]:
        try:
            proc = await asyncio.create_subprocess_exec(
                self.binary, *args, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=self._env,
            )
        except OSError as exc:
            raise ContainerRuntimeError("docker CLI недоступен") from exc
        limit = min(max(1, output_limit or self.output_limit), OUTPUT_LIMIT * 16)
        out_task = asyncio.create_task(_read_bounded(proc.stdout, limit, tail=tail))
        err_task = asyncio.create_task(_read_bounded(proc.stderr, limit, tail=tail))
        try:
            await asyncio.wait_for(proc.wait(), timeout=self.timeout_s)
            out, err = await asyncio.gather(out_task, err_task)
        except TimeoutError as exc:
            proc.kill()
            await proc.wait()
            await asyncio.gather(out_task, err_task, return_exceptions=True)
            raise ContainerCommandTimeout("docker CLI превысил срок ожидания") from exc
        except BaseException:
            proc.kill()
            await proc.wait()
            await asyncio.gather(out_task, err_task, return_exceptions=True)
            raise
        if out[1] or err[1]:
            raise ContainerRuntimeError("вывод docker CLI превышает лимит")
        code = int(proc.returncode or 0)
        if code and not allow_failure:
            raise ContainerRuntimeError("docker CLI отклонил команду")
        return code, out[0], err[0]

    @staticmethod
    def _missing(stderr: bytes) -> bool:
        text = stderr.decode("utf-8", errors="replace").lower()
        return "no such object" in text or "no such container" in text

    async def start(self, spec: SandboxSpec) -> str:
        argv = docker_run_argv(spec)
        _, stdout, _ = await self._call(*argv)
        ref = stdout.decode("ascii", errors="ignore").strip()
        if not _CONTAINER_ID.fullmatch(ref):
            raise ContainerRuntimeError("docker CLI вернул некорректную ссылку контейнера")
        return ref

    async def inspect(self, ref: str) -> ContainerState:
        if not _CONTAINER_ID.fullmatch(ref) and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", ref):
            raise ContainerRuntimeError("ссылка контейнера недопустима")
        code, stdout, stderr = await self._call(
            "container", "inspect", "--format", "{{json .State}}", ref, allow_failure=True
        )
        if code:
            if self._missing(stderr):
                return ContainerState("missing")
            raise ContainerRuntimeError("невозможно проверить состояние контейнера")
        try:
            state = json.loads(stdout)
            status = state["Status"]
            exit_code = state.get("ExitCode")
            if exit_code is not None and (isinstance(exit_code, bool) or not isinstance(exit_code, int)):
                raise ValueError
            if state.get("OOMKilled"):
                return ContainerState("oom", exit_code)
            if status == "running":
                return ContainerState("running")
            if status == "created":
                return ContainerState("created")
            if status in {"exited", "dead"}:
                return ContainerState("exited", exit_code)
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ContainerRuntimeError("docker CLI вернул некорректное состояние") from exc
        raise ContainerRuntimeError("docker CLI вернул неизвестное состояние")

    async def kill(self, ref: str) -> bool:
        state = await self.inspect(ref)
        if state.status == "missing":
            return True
        if state.status != "running":
            return True
        await self._call("kill", ref)
        state = await self.inspect(ref)
        return state.status in {"exited", "oom", "missing"}

    async def remove(self, ref: str) -> bool:
        state = await self.inspect(ref)
        if state.status == "missing":
            return True
        code, _, stderr = await self._call("rm", "-f", ref, allow_failure=True)
        if code and not self._missing(stderr):
            raise ContainerRuntimeError("невозможно удалить контейнер")
        return (await self.inspect(ref)).status == "missing"

    async def list_by_label(self, label: str) -> list[ContainerInfo]:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+(?:=[A-Za-z0-9_.-]+)?", label):
            raise ContainerRuntimeError("метка контейнера недопустима")
        _, stdout, _ = await self._call(
            "ps", "-a", "--filter", f"label={label}", "--format", "{{json .}}"
        )
        result = []
        for line in stdout.decode("utf-8", errors="strict").splitlines():
            try:
                row = json.loads(line)
                ref = row["ID"]
                raw_labels = row.get("Labels", "")
                labels = dict(part.split("=", 1) for part in raw_labels.split(",") if "=" in part)
                if not _CONTAINER_ID.fullmatch(ref):
                    raise ValueError
            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                raise ContainerRuntimeError("docker CLI вернул некорректный инвентарь") from exc
            result.append(ContainerInfo(ref, labels.get("swarmdeck.run_id")))
        return result

    async def logs_tail(self, ref: str, max_bytes: int) -> str:
        if not _CONTAINER_ID.fullmatch(ref) and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", ref):
            raise ContainerRuntimeError("ссылка контейнера недопустима")
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0:
            raise ValueError("max_bytes must be a non-negative integer")
        limit = min(max_bytes, self.output_limit)
        _, stdout, stderr = await self._call("logs", "--tail", "1000", ref, output_limit=max(1, limit * 2), tail=True)  # длинный лог — не ошибка: нужен хвост
        raw = (stdout + stderr)[-limit:] if limit else b""
        if not limit:
            return ""
        text = redact_text(raw.decode("utf-8", errors="replace"))[0]
        if len(text.encode("utf-8")) > limit:
            text = text.encode("utf-8")[-limit:].decode("utf-8", errors="replace")
        return text


__all__ = [
    "ContainerCommandTimeout", "ContainerRuntime", "ContainerRuntimeError", "ContainerState", "DockerCli",
    "SandboxMount", "SandboxSpec", "docker_run_argv",
]
