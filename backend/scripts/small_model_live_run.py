"""Живой прогон L10-SMALL-MODEL: researcher-задача queued→done через exact-мост 12081.

Поднимает изолированный стенд (своя БД, свои ключи 600, свой каталог артефактов), регистрирует
маршруты мостов штатным CLI (`deploy/register_small_model_sources.py`), запускает настоящий
`python -m swarmdeck.serve` (SWARMDECK_WORKER=1, SWARMDECK_LOCAL_HOST=1, модель — рабочий алиас),
создаёт одну researcher-задачу и ждёт её итог. В receipt — переходы состояний, summary, артефакты,
исходы модельных вызовов из журнала шлюза и код/время живой пробы моста.

Запуск на VPS (root или пользователь с доступом к PG и clients.json мостов):
    PYTHONPATH=backend python backend/scripts/small_model_live_run.py --dir /srv/work/…/live-run

Секреты не печатаются. Стенд одноразовый: БД `swarmdeck_l10sm` пересоздаётся (только своя).
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import secrets
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import quote

import httpx
import psycopg
from psycopg import sql
from sqlalchemy import select

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = BACKEND_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))

from swarmdeck.core.db import make_engine, make_sessionmaker, transaction  # noqa: E402
from swarmdeck.core.models.artifacts import ArtifactRow  # noqa: E402
from swarmdeck.core.models.core import AgentRun, Task  # noqa: E402
from swarmdeck.core.models.usage import UsageEventRow  # noqa: E402
from swarmdeck.db.roles import MIGRATOR, bootstrap_sql  # noqa: E402
from swarmdeck.services import tasks  # noqa: E402

DB_NAME = "swarmdeck_l10sm"
APP_ROLE = "swarmdeck_l10sm_app"
SOCKET_DIR = os.environ.get("PG_SOCKET_DIR", "/var/run/postgresql")
PRODUCER = uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/l10-small-model/producer")
PORT = int(os.environ.get("L10_LIVE_PORT", "8123"))
GOAL = (
    "Выясни условия бесплатного доступа к API Open-Meteo. Открой fetch официальную страницу "
    "https://open-meteo.com/en/pricing, выпиши квоты бесплатного тарифа и требования (нужна ли карта, "
    "регистрация, API-ключ) с дословными цитатами со страницы. Заверши действием finish с отчётом по шаблону; "
    "неизвестное — в unknown, не выдумывай."
)


def admin_dsn(dbname: str) -> str:
    return f"postgresql://{quote(getpass.getuser())}@/{dbname}?host={quote(SOCKET_DIR, safe='/')}"


def write_secret(path: Path, data: bytes) -> None:
    path.write_bytes(data)
    path.chmod(0o600)


def prepare_database(app_password: str) -> None:
    with psycopg.connect(admin_dsn("postgres"), autocommit=True, connect_timeout=5) as admin:
        admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(DB_NAME)))
        admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(APP_ROLE)))
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(DB_NAME)))
    with psycopg.connect(admin_dsn(DB_NAME), autocommit=True) as conn:
        conn.execute(bootstrap_sql())
        conn.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} IN ROLE swarmdeck_runtime").format(
                sql.Identifier(APP_ROLE), sql.Literal(app_password)
            )
        )
    env = {**os.environ, "SWARMDECK_MIGRATION_DSN": admin_dsn(DB_NAME)}
    done = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(BACKEND_DIR / "alembic.ini"), "-x", f"role={MIGRATOR}", "upgrade", "heads"],
        cwd=BACKEND_DIR, env=env, capture_output=True, text=True, check=False,
    )
    if done.returncode != 0:
        raise SystemExit(f"alembic upgrade не прошёл:\n{done.stderr[-2000:]}")


async def wait_healthz(url: str, seconds: float) -> bool:
    async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
        try:
            async with asyncio.timeout(seconds):
                while True:
                    try:
                        response = await client.get(url + "/healthz")
                        if response.status_code == 200:
                            return True
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.5)
        except TimeoutError:
            return False


async def observe(sessionmaker, task_id: uuid.UUID, seconds: float) -> dict:
    """Переходы состояний задачи и итог; модельные вызовы — из журнала шлюза (usage_events)."""
    transitions: list[dict] = []
    last = None
    snapshot = None
    timed_out = False
    try:
        async with asyncio.timeout(seconds):
            while True:
                async with transaction(sessionmaker) as session:
                    snapshot = await tasks.get_task_snapshot(session, task_id)
                if snapshot.state != last:
                    transitions.append({"state": snapshot.state, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
                    last = snapshot.state
                if snapshot.state in ("done", "failed", "cancelled"):
                    break
                await asyncio.sleep(2.0)
    except TimeoutError:
        timed_out = True
    calls: list[dict] = []
    async with transaction(sessionmaker) as session:
        rows = (await session.execute(
            select(UsageEventRow).where(UsageEventRow.task_id == task_id).order_by(UsageEventRow.occurred_at)
        )).scalars().all()
        for row in rows:
            calls.append({
                "outcome": row.outcome, "model": row.model, "service": row.service,
                "tokens_in": row.tokens_in, "tokens_out": row.tokens_out,
                "cost_usd": str(row.cost_usd) if row.cost_usd is not None else None,
                "cost_basis": row.cost_basis, "at": str(row.occurred_at),
            })
        run_rows = (await session.execute(
            select(AgentRun).where(AgentRun.task_id == task_id).order_by(AgentRun.issued_at)
        )).scalars().all()
        runs = [{"run_id": str(r.run_id), "status": r.status, "capabilities": list(r.capabilities)} for r in run_rows]
        artifact_rows = (await session.execute(
            select(ArtifactRow).where(ArtifactRow.task_id == task_id).order_by(ArtifactRow.created_at)
        )).scalars().all()
        task_artifacts = [
            {"artifact_id": str(a.artifact_id), "mime_type": a.mime_type, "classification": a.classification,
             "bytes": a.bytes, "state": a.state}
            for a in artifact_rows
        ]
        task_row = await session.get(Task, task_id)
        result = task_row.result if task_row is not None else None
    summary = (result or {}).get("summary", "") if isinstance(result, dict) else ""
    return {
        "task_id": str(task_id),
        "transitions": transitions,
        "final_state": snapshot.state if snapshot is not None else None,
        "result_outcome": snapshot.result_outcome if snapshot is not None else None,
        "summary": summary,
        "summary_bytes": len(summary.encode("utf-8")),
        "artifact_ids": [str(a) for a in (snapshot.artifact_ids if snapshot is not None else [])],
        "task_artifacts": task_artifacts,
        "limitations": (result or {}).get("limitations", []) if isinstance(result, dict) else [],
        "model_calls": calls,
        "runs": runs,
        "timed_out": timed_out or snapshot is None or snapshot.state not in ("done", "failed", "cancelled"),
    }


async def live_part(url: str, owner_id: uuid.UUID, args: argparse.Namespace, verdict: dict) -> bool:
    if not await wait_healthz(f"http://127.0.0.1:{PORT}", 60):
        verdict["stage"] = "serve_healthz"
        return False
    engine = make_engine(url)
    sessionmaker = make_sessionmaker(engine)
    try:
        async with transaction(sessionmaker) as session:
            created = await tasks.create_task(session, goal=GOAL, created_by=owner_id, role="researcher")
        task_id = uuid.UUID(created.task_id)
        verdict["queued_state"] = created.state
        observed = await observe(sessionmaker, task_id, args.timeout)
        verdict.update(observed)
    finally:
        await engine.dispose()
    # Приёмка пакета: queued→done, настоящий summary, артефакт задачи (доказательство fetch),
    # успешный модельный вызов. partial с честным отчётом — настоящий результат researcher (не validation_error).
    return (
        verdict.get("queued_state") == "queued"
        and verdict.get("final_state") == "done"
        and verdict.get("result_outcome") in ("completed", "partial")
        and verdict.get("summary_bytes", 0) > 0
        and bool(verdict.get("task_artifacts"))
        and any(c["outcome"] == "success" for c in verdict.get("model_calls", []))
        and not verdict.get("timed_out")
    )


def run(args: argparse.Namespace) -> int:
    stand = Path(args.dir).resolve()
    stand.mkdir(mode=0o700, parents=True, exist_ok=True)
    stand.chmod(0o700)
    app_password = secrets.token_urlsafe(24)
    owner_id = uuid.uuid4()
    prepare_database(app_password)
    url = f"postgresql+asyncpg://{APP_ROLE}:{quote(app_password, safe='')}@127.0.0.1:5432/{DB_NAME}"
    artifacts = stand / "artifacts"
    artifacts.mkdir(exist_ok=True)
    write_secret(stand / "master.key", secrets.token_bytes(32))
    write_secret(stand / "hmac.key", secrets.token_bytes(32))
    # csrf/feed читаются через read_secret_file со strip(): hex-строка не теряет байты на краях
    write_secret(stand / "csrf.key", secrets.token_hex(32).encode())
    write_secret(stand / "feed.key", secrets.token_hex(32).encode())

    env = {
        **os.environ,
        "SWARMDECK_DATABASE_URL": url,
        "SWARMDECK_OWNER_ID": str(owner_id),
        "SWARMDECK_CSRF_KEY_FILE": str(stand / "csrf.key"),
        "SWARMDECK_FEED_KEY_FILE": str(stand / "feed.key"),
        "SWARMDECK_MASTER_KEY_FILE": str(stand / "master.key"),
        "SWARMDECK_HMAC_KEY_FILE": str(stand / "hmac.key"),
        "SWARMDECK_ARTIFACT_DIR": str(artifacts),
        "SWARMDECK_TOOLS_PRODUCER_ID": str(PRODUCER),
        "SWARMDECK_WORKER": "1",
        "SWARMDECK_LOCAL_HOST": "1",
        "SWARMDECK_AGENT_MODEL": args.working_alias,
        "SWARMDECK_AGENT_MODEL_STRONG": args.working_alias,
        "SWARMDECK_BRIDGE_URLS": "http://127.0.0.1:12081/v1,http://127.0.0.1:12082/v1",
        "SWARMDECK_HOST": "127.0.0.1",
        "SWARMDECK_PORT": str(PORT),
        "SWARMDECK_AGENT_MAX_STEPS": str(args.max_steps),
        "SWARMDECK_AGENT_MAX_TOKENS": "8192",
        "SWARMDECK_GATEWAY_READ_TIMEOUT": str(args.read_timeout),
        "PYTHONPATH": f"{BACKEND_DIR}:{REPO_DIR}",
    }
    receipt_path = stand / "registration.json"
    registered = subprocess.run(
        [sys.executable, str(REPO_DIR / "deploy" / "register_small_model_sources.py"),
         "--primary-clients-json", str(args.primary_clients_json), "--primary-client", args.primary_client,
         "--reserve-clients-json", str(args.reserve_clients_json), "--reserve-client", args.reserve_client,
         "--working-alias", args.working_alias,
         "--receipt", str(receipt_path)],
        env=env, capture_output=True, text=True, check=False,
    )
    registration = json.loads(receipt_path.read_text()) if receipt_path.exists() else {"error": registered.stderr[-2000:]}
    if registered.returncode not in (0, 1):
        print(json.dumps({"verdict": "FAIL", "stage": "registration", "returncode": registered.returncode,
                          "registration": registration}, ensure_ascii=False))
        return 1
    # Код 1 — маршрут зарегистрирован, но проба не прошла: прогон продолжаем, чтобы зафиксировать
    # явное поведение задачи при недоступном источнике (без тихой подмены). Итог всё равно FAIL.

    serve_log = (stand / "serve.log").open("w")
    # Без -I: код должен браться из этого checkout (cwd/PYTHONPATH), а не из editable-установки чужого worktree.
    serve = subprocess.Popen(
        [sys.executable, "-B", "-m", "swarmdeck.serve"],
        cwd=BACKEND_DIR, env=env, stdout=serve_log, stderr=subprocess.STDOUT,
    )
    verdict: dict = {"verdict": "FAIL", "working_alias": args.working_alias, "registration": registration}
    try:
        ok = asyncio.run(live_part(url, owner_id, args, verdict))
        verdict["verdict"] = "PASS" if ok else "FAIL"
        return 0 if ok else 1
    finally:
        serve.send_signal(signal.SIGTERM)
        try:
            serve.wait(timeout=30)
        except subprocess.TimeoutExpired:
            serve.kill()
        serve_log.close()
        (stand / "verdict.json").write_text(json.dumps(verdict, ensure_ascii=False, indent=1) + "\n")
        print(json.dumps(verdict, ensure_ascii=False, indent=1))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dir", required=True, help="каталог стенда (создаётся с правами 700)")
    parser.add_argument("--timeout", type=float, default=600.0, help="секунд ожидания итога задачи")
    parser.add_argument("--max-steps", type=int, default=24)
    parser.add_argument("--read-timeout", type=float, default=300.0,
                        help="таймаут чтения ответа модели шлюзом; больше окна моста (210 с), чтобы не рвать генерацию")
    parser.add_argument("--primary-clients-json", type=Path, default=Path("/opt/own-opus-exact-20261116/clients.json"))
    parser.add_argument("--primary-client", default="main")
    parser.add_argument("--reserve-clients-json", type=Path, default=Path("/opt/small-model-reserve-12082/clients.json"))
    parser.add_argument("--reserve-client", default="swarmdeck")
    parser.add_argument("--working-alias", default="own/deepseek-4.1-flash",
                        choices=["own/deepseek-4.1-flash", "own/gpt-6.1-sol"],
                        help="рабочий алиас запуска: явный выбор резерва при недоступном основном — не тихая подмена")
    return run(parser.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
