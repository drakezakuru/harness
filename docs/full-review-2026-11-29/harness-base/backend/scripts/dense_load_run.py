"""Нагрузочный прогон плотного режима (L8-DENSE): N лёгких задач на одном узле.

Реальный end-to-end на стенде: мастер на PostgreSQL (миграции до head), узел с
объявленной ёмкостью лёгких слотов, воркер берёт задачи через `/api/roy/claim`
(общая база + шардинг по слотам) и выполняет их in-process. Адаптер модели
СИНТЕТИЧЕСКИЙ (латентность + токены): платных вызовов и реальных моделей нет.

Запуск (из backend/):
    PYTHONPATH=. python scripts/dense_load_run.py --tasks 100 --slots 100 \
        --model-concurrency 8 --latency 0.02 --out /tmp/dense-load.json

Отчёт: время (wall), память (peak RSS), пиковая конкурентность, ошибки, токены.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import resource
import secrets
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy import func, select
from sqlalchemy.engine import URL

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from swarmdeck.api.app import create_app  # noqa: E402
from swarmdeck.api.testing import FixedOwnerAuthenticator  # noqa: E402
from swarmdeck.core.db import make_engine, make_sessionmaker, transaction  # noqa: E402
from swarmdeck.core.models.core import Task  # noqa: E402
from swarmdeck.core.models.roy_control import RoyJobSpec  # noqa: E402
from swarmdeck.db.roles import MIGRATOR, RUNTIME, ensure_roles_sql  # noqa: E402
from swarmdeck.roy_control import nodes, queue  # noqa: E402
from swarmdeck.roy_control.routes import router as roy_router  # noqa: E402
from swarmdeck.runtime.dense import InProcessExecutor, LightSpec, ModelReply  # noqa: E402
from swarmdeck.services.roy_worker import RoyApi, Worker, WorkerConfig  # noqa: E402

OWNER = uuid.UUID(int=101)
ADMIN_DSN = os.environ.get("SWARMDECK_TEST_PG_ADMIN_DSN") or "postgresql://root@/postgres?host=/var/run/postgresql"


def _setup_db() -> tuple[dict, str, psycopg.Connection]:
    parts = conninfo_to_dict(ADMIN_DSN)
    admin = psycopg.connect(ADMIN_DSN, autocommit=True, connect_timeout=5)
    admin.execute(ensure_roles_sql())
    name = f"swd_dense_{int(time.time())}_{os.getpid()}_{secrets.token_hex(3)}"
    admin.execute(f'CREATE DATABASE "{name}"')
    user = parts.get("user", "root")
    host = parts.get("host", "/var/run/postgresql")
    if host.startswith("/"):
        port = f"&port={parts['port']}" if parts.get("port") else ""
        sync = f"postgresql://{user}@/{name}?host={host}{port}"
    else:
        sync = f"postgresql://{user}@{host}:{parts.get('port', '5432')}/{name}"
    with psycopg.connect(sync, autocommit=True) as conn:
        conn.execute(f"GRANT CREATE ON SCHEMA public TO {MIGRATOR}")
    env = {**os.environ, "SWARMDECK_MIGRATION_DSN": sync}
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(BACKEND_DIR / "alembic.ini"),
         "-x", f"role={MIGRATOR}", "upgrade", "heads"],
        cwd=BACKEND_DIR, env=env, capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        raise RuntimeError(f"alembic upgrade не прошёл:\n{proc.stderr[-3000:]}")
    return parts, name, admin


def _async_url(parts: dict, dbname: str) -> URL:
    return URL.create(
        "postgresql+asyncpg",
        username=parts.get("user"),
        password=parts.get("password") or None,
        host=parts.get("host"),
        port=int(parts["port"]) if parts.get("port") else None,
        database=dbname,
    )


async def _count_states(sessionmaker) -> dict[str, int]:
    async with transaction(sessionmaker) as session:
        rows = (
            await session.execute(
                select(Task.state, func.count())
                .join(RoyJobSpec, RoyJobSpec.task_id == Task.id)
                .group_by(Task.state)
            )
        ).all()
    return {state: int(count) for state, count in rows}


async def run(args: argparse.Namespace) -> dict:
    parts, db_name, admin = _setup_db()
    async_url = _async_url(parts, db_name)

    import swarmdeck.api.app as app_module

    app_module.discover_routers = lambda: []
    engine = make_engine(async_url, role=RUNTIME)
    sessionmaker = make_sessionmaker(engine)
    work_root = tempfile.mkdtemp(prefix="dense-load-")
    try:
        app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
        app.include_router(roy_router)

        async with transaction(sessionmaker) as session:
            node, token = await nodes.register(
                session, name="dense-load-node", roles=["swarmdeck"],
                max_agents=1, max_light_agents=args.slots, owner_id=OWNER,
            )
        node_id = node["node_id"]
        job_ids = []
        async with transaction(sessionmaker) as session:
            for i in range(args.tasks):
                job = await queue.enqueue(
                    session, prompt=f"лёгкая задача {i}: разведай источник",
                    title=f"light-{i}", runtime="in-process",
                    params={"light_kind": "model"}, model=args.model, owner_id=None,
                )
                job_ids.append(job["job_id"])

        import httpx

        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://dense")
        api = RoyApi("http://dense", token, node_name="dense-load-node", node_id=node_id, client=client)

        async def synthetic_model(spec: LightSpec) -> ModelReply:
            await asyncio.sleep(args.latency)
            return ModelReply(text=f"synthetic:{spec.job_id}", tokens_in=120, tokens_out=80)

        executor = InProcessExecutor(
            max_concurrent=args.slots,
            model_concurrency=args.model_concurrency,
            model_call=synthetic_model,
            task_timeout_sec=args.task_timeout,
            metrics_path=Path(work_root) / "light-metrics.jsonl",
        )
        cfg = WorkerConfig(
            api_base="http://dense", node_name="dense-load-node", node_id=node_id,
            token_file=None, zones=("swarmdeck",), work_root=work_root,
            base_dir=str(Path(work_root) / "roy-base"),
            dirprefix=str(Path(work_root) / "roy-"),
            roy_bin=str(Path(work_root) / "roy"), use_cgroups=False,
            light_slots=args.slots, light_model_concurrency=args.model_concurrency,
        )
        worker = Worker(cfg, api=api, executor=executor)

        rss_before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        start = time.monotonic()
        deadline = start + args.timeout
        ticks = 0
        while time.monotonic() < deadline:
            await worker.tick()
            ticks += 1
            states = await _count_states(sessionmaker)
            finished = states.get("done", 0) + states.get("failed", 0) + states.get("cancelled", 0)
            if finished >= args.tasks:
                break
            await asyncio.sleep(0.005)
        wall = time.monotonic() - start
        rss_after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss

        states = await _count_states(sessionmaker)
        totals = executor.metrics.totals()
        report = {
            "tasks_requested": args.tasks,
            "light_slots_declared": args.slots,
            "model_concurrency": args.model_concurrency,
            "configured_model": args.model,
            "model_latency_sec": args.latency,
            "wall_sec": round(wall, 3),
            "ticks": ticks,
            "peak_rss_mb": round(rss_after / 1024, 1),
            "rss_delta_mb": round((rss_after - rss_before) / 1024, 1),
            "peak_concurrent_light": executor.peak_running,
            "peak_concurrent_model": executor.peak_model_running,
            "db_states": states,
            "metrics": totals,
            "errors": states.get("failed", 0) + states.get("cancelled", 0),
            "completed": states.get("done", 0),
            "model_adapter": "synthetic (no paid calls)",
        }
        await worker.shutdown()
        await client.aclose()
        return report
    finally:
        await engine.dispose()
        admin.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
        admin.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="нагрузочный прогон плотного режима L8-DENSE")
    parser.add_argument("--tasks", type=int, default=100)
    parser.add_argument("--slots", type=int, default=100)
    parser.add_argument("--model-concurrency", type=int, default=8)
    parser.add_argument("--model", default="own/gpt-6.1-sol", help="configured model (execution is synthetic)")
    parser.add_argument("--latency", type=float, default=0.02)
    parser.add_argument("--task-timeout", type=float, default=60.0)
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--out", default="")
    args = parser.parse_args()
    report = asyncio.run(run(args))
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    ok = report["completed"] == args.tasks and report["errors"] == 0
    print(f"\nLOAD_RUN {'PASS' if ok else 'FAIL'}: {report['completed']}/{args.tasks} done, "
          f"{report['errors']} errors, wall={report['wall_sec']}s, "
          f"peak_light={report['peak_concurrent_light']}, peak_rss={report['peak_rss_mb']}MB")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
