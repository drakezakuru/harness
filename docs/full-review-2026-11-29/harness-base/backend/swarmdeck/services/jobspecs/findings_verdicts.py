"""Вердикт `finding-researcher`: раз в минуту разобрать завершённые задачи роли.

Зачем отдельная джоба. Вердикт роли — это не событие исполнения, а разбор уже
записанного итога (`tasks.result.summary`). Планировщик и так ведёт фоновые
работы; отдельный вечный цикл в процессе был бы ещё одной точкой падения.
Минута — потому что вердикт открывает следующий этап находки (claim) и ждать
его часами незачем.

`REQUIRES_OWNER` держим включённым: джоба живёт в рабочем процессе владельца,
как остальные доменные работы находок; сам скоуп идёт по `tasks.created_by`.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from swarmdeck.core.db import transaction
from swarmdeck.services import finding_verdicts
from swarmdeck.services.scheduler import JobSpec

NAME = "findings_verdicts"
SCHEDULE = {"kind": "cron", "timezone": "UTC", "expression": "* * * * *"}
NEEDS_NETWORK = False
REQUIRES_OWNER = True


def handler(ctx: Any) -> JobSpec:
    async def run(job: Any, due: datetime) -> str:
        async with transaction(ctx.sessionmaker) as session:
            counts = await finding_verdicts.sync(session, now=due)
        return (
            f"отчётов: {counts['tasks']}, вердиктов записано: {counts['applied']}, "
            f"без находки: {counts['unlinked']}"
        )

    return JobSpec(run, needs_network=NEEDS_NETWORK)
