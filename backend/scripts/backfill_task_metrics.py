#!/usr/bin/env python3
"""Idempotent batched backfill for task_metrics from terminal tasks (P1-2)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from swarmdeck.core.models.core import Task  # noqa: E402
from swarmdeck.core.models.task_metrics import TaskMetricsRow  # noqa: E402
from swarmdeck.services import task_metrics  # noqa: E402
from swarmdeck.wire.enums import TERMINAL_TASK_STATES  # noqa: E402


async def backfill(session: AsyncSession, *, batch_size: int = 200) -> dict[str, int]:
    """Backfill terminal tasks missing from task_metrics; idempotent across re-runs."""
    inserted = 0
    skipped = 0
    total = 0
    offset = 0

    while True:
        stmt = (
            select(Task)
            .where(Task.state.in_(tuple(TERMINAL_TASK_STATES)))
            .order_by(Task.created_at, Task.id)
            .limit(batch_size)
            .offset(offset)
        )
        batch = (await session.execute(stmt)).scalars().all()
        if not batch:
            break
        existing_ids = set(
            (
                await session.execute(
                    select(TaskMetricsRow.task_id).where(
                        TaskMetricsRow.task_id.in_([t.id for t in batch])
                    )
                )
            ).scalars().all()
        )
        for task in batch:
            total += 1
            if task.id in existing_ids:
                skipped += 1
                continue
            ok = await task_metrics.record_task_metrics(session, task)
            if ok:
                inserted += 1
            else:
                skipped += 1
        offset += batch_size

    return {"total_terminal": total, "inserted": inserted, "skipped": skipped}


async def _main_async(dsn: str, batch_size: int) -> int:
    engine = create_async_engine(dsn)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sm() as session:
            async with session.begin():
                summary = await backfill(session, batch_size=batch_size)
        print(json.dumps(summary, indent=2))
        return 0
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Backfill task_metrics idempotently")
    parser.add_argument("--dsn", required=True, help="SQLAlchemy async PostgreSQL DSN")
    parser.add_argument("--batch-size", type=int, default=200)
    args = parser.parse_args(argv)
    return asyncio.run(_main_async(args.dsn, args.batch_size))


if __name__ == "__main__":
    sys.exit(main())
