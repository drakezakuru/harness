"""Ночной перенос шагов неактивных задач в архив: `python -m swarmdeck.services.agent_events_archive_cli [--dry-run]`.

Строки удаляются из БД только после записи и сверки архива. Каталог — `SWARMDECK_AGENT_EVENTS_ARCHIVE_DIR`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import text

from swarmdeck.core.db import make_engine, make_sessionmaker, transaction
from swarmdeck.services import agent_events_archive as arc

DEFAULT_DIR = "/srv/swarmdeck/data/agent-events-archive"


async def _run(dry_run: bool) -> dict:
    url = os.environ.get("SWARMDECK_DATABASE_URL", "").strip()
    if not url:
        raise SystemExit("SWARMDECK_DATABASE_URL не задан")
    directory = Path(os.environ.get("SWARMDECK_AGENT_EVENTS_ARCHIVE_DIR", DEFAULT_DIR))
    now = datetime.now(UTC)
    engine = make_engine(url)
    maker = make_sessionmaker(engine)
    archived: list[str] = []
    try:
        async with transaction(maker) as session:
            rows = (await session.execute(text("SELECT task_id, MAX(created_at) AS last FROM agent_events GROUP BY task_id"))).all()
            for task_id in arc.select_inactive({str(r.task_id): r.last for r in rows}, now):
                events = [
                    {"seq": r.seq, "kind": r.kind, "tool": r.tool, "file": r.file, "summary": r.summary, "payload": r.payload,
                     "created_at": r.created_at.isoformat()}
                    for r in (await session.execute(text(
                        "SELECT seq, kind, tool, file, summary, payload, created_at FROM agent_events WHERE task_id = :t ORDER BY seq"
                    ), {"t": task_id})).all()
                ]
                if not dry_run:
                    arc.write_archive(directory, task_id, events, now)
                    await session.execute(text("DELETE FROM agent_events WHERE task_id = :t"), {"t": task_id})
                archived.append(task_id)
    finally:
        await engine.dispose()
    purged, low, big = await asyncio.to_thread(_housekeeping, directory, now, dry_run)
    return {"archived": archived, "purged": purged, "disk_low": low, "size_alert": big, "dry_run": dry_run}


def _housekeeping(directory: Path, now: datetime, dry_run: bool) -> tuple[list[str], bool, bool]:
    """Файловые операции архива — в рабочем потоке: в событийном цикле им не место."""
    if not directory.exists():
        return [], False, False
    purged = [] if dry_run else arc.purge_expired(directory, now)
    return purged, arc.disk_low(directory), arc.size_alert(directory)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-events-archive")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--restore", default="", help="task_id: проверить и вывести события из архива")
    args = parser.parse_args(argv)
    if args.restore:
        directory = Path(os.environ.get("SWARMDECK_AGENT_EVENTS_ARCHIVE_DIR", DEFAULT_DIR))
        for event in arc.restore(directory, args.restore):
            print(json.dumps(event, ensure_ascii=False, sort_keys=True))
        return 0
    report = asyncio.run(_run(args.dry_run))
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 3 if report["disk_low"] or report["size_alert"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
