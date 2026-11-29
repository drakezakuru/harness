"""SSE-хвост лога агента: только хвост файла, явное усечение и редактирование секретов.

Канал нужен панели «Рой» для живого лога без опроса всего файла: первый `snapshot`
уходит сразу, дальше — только новые строки. Размер стартового и одного инкрементального
чтения ограничен `MAX_TAIL_BYTES`; строки прогоняются через `redact_text`, поэтому
секреты не попадают в SSE (B1/B2/B5).
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from dontdo.guards.secrets import redact_text
from swarmdeck.services.agent_registry import DEFAULT_LOG_ROOTS, MAX_TAIL_BYTES, MAX_TAIL_LINES
from swarmdeck.services.roy_integrator import protected_reason
from swarmdeck.wire.errors import ErrorCode, SwarmError

POLL_SECONDS = 0.5
HEARTBEAT_SECONDS = 15.0
MAX_STREAM_BYTES = MAX_TAIL_BYTES
MAX_STREAM_LINES = MAX_TAIL_LINES
SSE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Accel-Buffering": "no",
}


def _inside(path: str, root: str) -> bool:
    base = os.path.normpath(root)
    return path == base or path.startswith(base + os.sep)


def safe_log_path(path: str | Path | None, *, roots: tuple[str, ...] = DEFAULT_LOG_ROOTS) -> str | None:
    """Канонический путь лога внутри разрешённых корней и вне защищённых мест.

    `realpath` обязателен: запись реестра может указывать на симлинк, ведущий в `/etc`
    или к секретам, — текстовой проверки префикса для SSE недостаточно.
    """
    if path is None:
        return None
    real = os.path.realpath(str(path))
    if not any(_inside(real, root) for root in roots):
        raise SwarmError(ErrorCode.forbidden)
    if protected_reason(real):
        raise SwarmError(ErrorCode.forbidden)
    return real


def _redact(lines: list[str]) -> list[str]:
    return [redact_text(line)[0] for line in lines]


def _sse(event: str, payload: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


class AgentLogTail:
    """Инкрементальное чтение лога с байтовым курсором и защитой от ротации/усечения."""

    def __init__(
        self,
        path: str | Path | None,
        *,
        max_bytes: int = MAX_STREAM_BYTES,
        max_lines: int = MAX_STREAM_LINES,
    ) -> None:
        self.path = Path(path) if path is not None else None
        self.max_bytes = max_bytes
        self.max_lines = max_lines
        self.offset = 0
        self.missing = True

    def snapshot(self) -> dict[str, Any]:
        """Хвост не больше `max_bytes`/`max_lines`; первая обрезанная строка выкидывается."""
        if self.path is None:
            self.offset = 0
            self.missing = True
            return {"path": None, "missing": True, "truncated": False, "lines": [], "offset": 0}
        try:
            with self.path.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                start = max(0, size - self.max_bytes)
                fh.seek(start)
                chunk = fh.read(size - start)
        except OSError:
            self.offset = 0
            self.missing = True
            return {"path": str(self.path), "missing": True, "truncated": False, "lines": [], "offset": 0}

        self.offset = size
        self.missing = False
        truncated = size > len(chunk)
        lines = chunk.decode("utf-8", errors="replace").splitlines()
        if truncated and lines:
            lines = lines[1:]
        if len(lines) > self.max_lines:
            lines = lines[-self.max_lines :]
            truncated = True
        return {
            "path": str(self.path),
            "missing": False,
            "truncated": truncated,
            "lines": _redact(lines),
            "offset": self.offset,
        }

    def poll(self) -> dict[str, Any] | None:
        """Новые полные строки или служебное событие (`reset`/`missing`); None — изменений нет."""
        if self.path is None:
            if not self.missing:
                self.missing = True
                return {"missing": True, "path": None, "lines": [], "offset": 0}
            return None
        if self.missing:
            # файл появился после старта потока — отдаём его как новый snapshot
            try:
                self.path.stat()
            except OSError:
                return None
            return {"reset": True, **self.snapshot()}
        try:
            with self.path.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                if size < self.offset:
                    return {"reset": True, **self.snapshot()}  # файл пересоздан/усечён
                if size == self.offset:
                    return None
                fh.seek(self.offset)
                chunk = fh.read(min(self.max_bytes, size - self.offset))
        except OSError:
            self.missing = True
            return {"missing": True, "path": str(self.path), "lines": [], "offset": self.offset}

        cut = chunk.rfind(b"\n")
        if cut < 0:
            if len(chunk) < self.max_bytes:
                return None  # неполная строка: ждём следующий байт/перевод строки
            complete = chunk  # одна гигантская строка — отдаём ограниченный кусок, явного флага достаточно
        else:
            complete = chunk[: cut + 1]
        lines = complete.decode("utf-8", errors="replace").splitlines()
        self.offset += len(complete)
        dropped = 0
        truncated = cut < 0
        if len(lines) > self.max_lines:
            dropped = len(lines) - self.max_lines
            lines = lines[-self.max_lines :]
            truncated = True
        return {
            "path": str(self.path),
            "missing": False,
            "truncated": truncated,
            "dropped": dropped,
            "lines": _redact(lines),
            "offset": self.offset,
        }


def read_snapshot(
    path: str | Path | None,
    *,
    max_bytes: int = MAX_STREAM_BYTES,
    max_lines: int = MAX_STREAM_LINES,
) -> dict[str, Any]:
    """Однократный хвост (для тестов и переиспользования без SSE)."""
    return AgentLogTail(path, max_bytes=max_bytes, max_lines=max_lines).snapshot()


async def stream_log(
    path: str | Path | None,
    *,
    agent_id: str = "",
    max_bytes: int = MAX_STREAM_BYTES,
    max_lines: int = MAX_STREAM_LINES,
    poll_seconds: float = POLL_SECONDS,
    heartbeat_seconds: float = HEARTBEAT_SECONDS,
) -> AsyncIterator[str]:
    """SSE: snapshot сразу, затем только новые строки. Первый кадр не ждёт таймера."""
    tail = AgentLogTail(path, max_bytes=max_bytes, max_lines=max_lines)
    snapshot = await asyncio.to_thread(tail.snapshot)
    yield _sse("snapshot", {"agent_id": agent_id, **snapshot})
    missing = bool(snapshot["missing"])
    last_beat = time.monotonic()
    while True:
        await asyncio.sleep(poll_seconds)
        change = await asyncio.to_thread(tail.poll)
        if change is not None:
            if change.get("reset"):
                payload = {key: value for key, value in change.items() if key != "reset"}
                yield _sse("snapshot", {"agent_id": agent_id, **payload})
                missing = bool(change.get("missing"))
            elif change.get("missing"):
                if not missing:
                    yield _sse("log.missing", {"agent_id": agent_id, **change})
                missing = True
            else:
                missing = False
                yield _sse("log", {"agent_id": agent_id, **change})
        if time.monotonic() - last_beat >= heartbeat_seconds:
            yield ": heartbeat\n\n"
            last_beat = time.monotonic()