"""Запуск внешних команд хоста (docker, iptables). Подменяется в тестах; секреты сюда не передаются."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class RunResult:
    returncode: int
    stdout: str
    stderr: str = ""


Runner = Callable[[Sequence[str], float], Awaitable[RunResult]]


async def run_command(argv: Sequence[str], limit: float = 30.0) -> RunResult:
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL
        )
    except FileNotFoundError:
        return RunResult(127, "", f"{argv[0]}: не найдено")
    try:
        out, err = await asyncio.wait_for(proc.communicate(), limit)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return RunResult(124, "", "таймаут")
    return RunResult(proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace"))
