"""Code-as-action: агент отдаёт один Python-блок, рантайм исполняет его в рабочем каталоге.

Исполнение ограничено по времени и памяти. Сетевое пространство имён используется
после успешного пробного запуска. Блок Python всегда ограничивает свой модуль socket;
наблюдение отдельно сообщает о доступности изоляции на уровне ОС.
Результат — наблюдение для агента (stdout/stderr, код выхода, лимиты, пометки усечения).
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from swarmdeck.services import aci_contract as aci

CODE_ACTION_MAX_BYTES = 32_768
CODE_ACTION_DEFAULT_TIMEOUT_SEC = 30.0
CODE_ACTION_MIN_TIMEOUT_SEC = 0.2
CODE_ACTION_MAX_TIMEOUT_SEC = 120.0
CODE_ACTION_DEFAULT_MEMORY_MB = 512
CODE_ACTION_MIN_MEMORY_MB = 128
CODE_ACTION_MAX_MEMORY_MB = 2048
TIMEOUT_EXIT_CODE = 124

_BOOTSTRAP = '''\
import resource, socket, sys

def _deny_network(*args, **kwargs):
    raise PermissionError("network disabled by code-action")

socket.socket = _deny_network
socket.create_connection = _deny_network
socket.getaddrinfo = _deny_network
socket.socketpair = _deny_network

try:
    resource.setrlimit(resource.RLIMIT_AS, ({memory_bytes}, {memory_bytes}))
    resource.setrlimit(resource.RLIMIT_CPU, ({cpu_seconds}, {cpu_seconds}))
except (ValueError, OSError) as exc:
    print(f"code-action: limits unavailable: {{type(exc).__name__}}: {{exc}}", file=sys.stderr)

exec(compile({source!r}, "<code-action>", "exec"), {{"__name__": "__main__"}})
'''


@dataclass(frozen=True)
class CodeLimits:
    timeout_sec: float = CODE_ACTION_DEFAULT_TIMEOUT_SEC
    memory_mb: int = CODE_ACTION_DEFAULT_MEMORY_MB
    result_chars: int = 20_000

    def validated(self) -> CodeLimits:
        timeout = min(max(float(self.timeout_sec), CODE_ACTION_MIN_TIMEOUT_SEC), CODE_ACTION_MAX_TIMEOUT_SEC)
        memory = min(max(int(self.memory_mb), CODE_ACTION_MIN_MEMORY_MB), CODE_ACTION_MAX_MEMORY_MB)
        chars = min(max(int(self.result_chars), aci.ACI_MIN_RESULT_CHARS), aci.ACI_MAX_RESULT_CHARS)
        return CodeLimits(timeout, memory, chars)


@dataclass(frozen=True)
class CodeResult:
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    memory_limited: bool
    network_disabled: bool
    network_namespace: bool
    root: str
    limits: CodeLimits
    limitations: tuple[str, ...] = ()

    def observation(self) -> str:
        report = {
            "status": "timeout" if self.timed_out else ("ok" if self.exit_code == 0 else "error"),
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "root": self.root,
            "limits": {
                "timeout_sec": self.limits.timeout_sec,
                "memory_mb": self.limits.memory_mb,
                "result_chars": self.limits.result_chars,
            },
            "network_disabled": self.network_disabled,
            "network_namespace": self.network_namespace,
            "memory_limited": self.memory_limited,
            "limitations": list(self.limitations),
        }
        return aci.clip_result(json.dumps(report, ensure_ascii=False), self.limits.result_chars, label="ACI code")

    def to_dict(self) -> dict[str, Any]:
        return json.loads(self.observation())


def _env() -> dict[str, str]:
    keep = ("PATH", "LANG", "LC_ALL", "TZ", "HOME")
    env = {key: value for key, value in os.environ.items() if key in keep}
    env["PATH"] = env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["PYTHONNOUSERSITE"] = "1"
    return env


def _network_namespace_command() -> list[str]:
    unshare = shutil.which("unshare", path=os.defpath)
    if unshare is None:
        return []
    prefix = [unshare, "--net", "--"]
    try:
        probe = subprocess.run(
            [*prefix, "true"], cwd="/", env={"PATH": os.defpath, "LC_ALL": "C"},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=2, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    return prefix if probe.returncode == 0 else []


def execute_code(
    code: str,
    *,
    root: str | Path,
    limits: CodeLimits | None = None,
    python: str | None = None,
    use_namespace: bool = True,
) -> CodeResult:
    """Исполнить блок в `root`; сетевое пространство имён — когда доступно, иначе запрет сокетов."""
    if not isinstance(code, str) or not code.strip():
        raise ValueError("код должен быть непустой строкой")
    if len(code.encode("utf-8")) > CODE_ACTION_MAX_BYTES:
        raise ValueError(f"код больше {CODE_ACTION_MAX_BYTES} байт")
    base = Path(root).resolve()
    if not base.is_dir():
        raise ValueError(f"рабочий каталог не найден: {root}")
    bounds = (limits or CodeLimits()).validated()
    wrapper = _BOOTSTRAP.format(
        memory_bytes=bounds.memory_mb * 1024 * 1024,
        cpu_seconds=max(1, int(bounds.timeout_sec) + 1),
        source=code,
    )
    interpreter = python or sys.executable
    prefix = _network_namespace_command() if use_namespace else []
    namespace = bool(prefix)
    argv = [*prefix, interpreter, "-I", "-B", "-c", wrapper]
    limitations: list[str] = []
    if not namespace:
        limitations.append("network_namespace=unavailable")
    proc = subprocess.Popen(
        argv, cwd=str(base), env=_env(), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
    )
    timed_out = False
    try:
        out, err = proc.communicate(timeout=bounds.timeout_sec)
        exit_code = proc.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        exit_code = TIMEOUT_EXIT_CODE
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()
        out, err = proc.communicate()
    stdout = out.decode("utf-8", "replace")
    stderr = err.decode("utf-8", "replace")
    if timed_out:
        limitations.append(f"timeout={bounds.timeout_sec:g}s: процесс убит")
    if not namespace:
        limitations.append("network_scope=python-socket-denial")
    return CodeResult(
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
        memory_limited="MemoryError" in stderr,
        network_disabled=namespace,
        network_namespace=namespace,
        root=str(base),
        limits=bounds,
        limitations=tuple(limitations),
    )


__all__ = [
    "CODE_ACTION_MAX_BYTES", "CODE_ACTION_MAX_MEMORY_MB", "CODE_ACTION_MAX_TIMEOUT_SEC",
    "CODE_ACTION_MIN_MEMORY_MB", "CODE_ACTION_MIN_TIMEOUT_SEC", "TIMEOUT_EXIT_CODE",
    "CodeLimits", "CodeResult", "execute_code",
]
