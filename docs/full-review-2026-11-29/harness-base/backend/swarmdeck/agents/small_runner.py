"""L10-SMALL-POOL: запуск цикла агента через пул малых агентов (`services/small_pool.py`).

Малый агент — обычный `run_agent` в процессе службы, но стартует только после допуска пула
(слот + RAM/CPU хоста). Большие roy-задачи идут видом `roy` и получают резерв слотов/памяти.
"""

from __future__ import annotations

from typing import Any

from swarmdeck.agents.contracts import AgentBootstrap
from swarmdeck.agents.loop import AgentPort, LoopResult, run_agent
from swarmdeck.services.small_pool import SmallAgentPool


async def run_small_agent(
    pool: SmallAgentPool, bootstrap: AgentBootstrap, system_prompt: str, port: AgentPort, **loop_kwargs: Any
) -> LoopResult:
    """Поставить малый агент в очередь пула и дождаться его итога (FIFO, допуск по ресурсам)."""
    future = pool.submit(
        "small",
        lambda: run_agent(bootstrap, system_prompt, port, **loop_kwargs),
        name=f"small:{bootstrap.task_id}",
    )
    return await future


async def run_roy_agent(
    pool: SmallAgentPool, bootstrap: AgentBootstrap, system_prompt: str, port: AgentPort, **loop_kwargs: Any
) -> LoopResult:
    """Большая roy-задача в том же процессе: резерв пула, малые её не вытесняют."""
    future = pool.submit(
        "roy",
        lambda: run_agent(bootstrap, system_prompt, port, **loop_kwargs),
        name=f"roy:{bootstrap.task_id}",
    )
    return await future
