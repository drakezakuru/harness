"""Подставной контейнерный runtime для unit и PostgreSQL integration тестов."""

from __future__ import annotations

from dataclasses import dataclass, field

from dontdo.guards.secrets import redact_text
from swarmdeck.runtime.containers import (
    ContainerState,
    SandboxSpec,
    docker_run_argv,
)
from swarmdeck.services.recovery import ContainerInfo


@dataclass
class FakeContainerRuntime:
    states: dict[str, ContainerState] = field(default_factory=dict)
    specs: dict[str, SandboxSpec] = field(default_factory=dict)
    argv: dict[str, list[str]] = field(default_factory=dict)
    logs: dict[str, str] = field(default_factory=dict)
    start_error: Exception | None = None
    _next_id: int = 1

    async def start(self, spec: SandboxSpec) -> str:
        args = docker_run_argv(spec)
        if self.start_error is not None:
            error, self.start_error = self.start_error, None
            raise error
        ref = f"{self._next_id:012x}"
        self._next_id += 1
        self.specs[ref] = spec
        self.argv[ref] = args
        self.states[ref] = ContainerState("running")
        return ref

    async def inspect(self, ref: str) -> ContainerState:
        return self.states.get(ref, ContainerState("missing"))

    async def kill(self, ref: str) -> bool:
        state = await self.inspect(ref)
        if state.status == "missing":
            return False
        self.states[ref] = ContainerState("exited", state.exit_code if state.exit_code is not None else 137)
        return True

    async def remove(self, ref: str) -> bool:
        if ref not in self.states:
            return True
        self.states.pop(ref, None)
        self.specs.pop(ref, None)
        self.argv.pop(ref, None)
        self.logs.pop(ref, None)
        return True

    async def list_by_label(self, label: str) -> list[ContainerInfo]:
        key, separator, expected = label.partition("=")
        matches = []
        for ref, spec in self.specs.items():
            value = spec.labels.get(key)
            if value is not None and (not separator or value == expected):
                matches.append(ContainerInfo(ref, spec.labels.get("swarmdeck.run_id")))
        return matches

    async def logs_tail(self, ref: str, max_bytes: int) -> str:
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0:
            raise ValueError("max_bytes must be a non-negative integer")
        if max_bytes == 0:
            return ""
        text = self.logs.get(ref, "")
        raw = text.encode("utf-8")[-max_bytes:]
        safe = redact_text(raw.decode("utf-8", errors="replace"))[0]
        if len(safe.encode("utf-8")) > max_bytes:
            safe = safe.encode("utf-8")[-max_bytes:].decode("utf-8", errors="replace")
        return safe

    def set_state(self, ref: str, status: str, exit_code: int | None = None) -> None:
        if status not in {"created", "running", "exited", "oom", "missing"}:
            raise ValueError("unknown container state")
        self.states[ref] = ContainerState(status, exit_code)


__all__ = ["FakeContainerRuntime"]
