"""Локальный синтетический стенд для проверки панели в браузере.

`python scripts/dev_stand.py [--dir /tmp/swarmdeck-stand]` создаёт базу `swarmdeck_stand` (роли, миграции), логин-роль с правами
runtime, владельца со случайным паролем, несколько синтетических платных вызовов (успешный, с неопределённым исходом и один,
который ставит блокировку бюджета) и одну находку с доказательством (страница загружается через подставной транспорт). Пишет в каталог стенда `env.sh`, ключи и `owner-password` (права 600) и печатает их пути.
Дальше: `set -a; . <dir>/env.sh; set +a; python -m swarmdeck.serve`, в другой оболочке `cd panel && pnpm dev`.

Только для разработки: данные случайные и одноразовые, сеть и реальные ключи не используются (источник — подставной транспорт)."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import secrets
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import quote

import httpx
import psycopg
from psycopg import sql

from swarmdeck.core.db import make_engine, make_sessionmaker, transaction
from swarmdeck.db.roles import MIGRATOR, bootstrap_sql
from swarmdeck.gateway.models import StaticSources
from swarmdeck.gateway.relay import Gateway
from swarmdeck.services import findings
from swarmdeck.services.artifacts import ArtifactStorage
from swarmdeck.services.owner_sessions import OwnerSessions
from swarmdeck.services.tools import ToolService
from swarmdeck.testing.gateway import Upstream, auth_of, chat_body, completion, paid_spec, source_of
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import SwarmError

BACKEND_DIR = Path(__file__).resolve().parents[1]
DB_NAME = "swarmdeck_stand"
APP_ROLE = "swarmdeck_stand_app"
SOCKET_DIR = os.environ.get("PG_SOCKET_DIR", "/var/run/postgresql")
PRODUCER = uuid.UUID(int=72)  # доверенный производитель model_safe-артефактов (SWARMDECK_TOOLS_PRODUCER_ID)
OFFER_PAGE = "<h1>Acme: кредиты новым аккаунтам</h1><p>Получите $80 на API без карты в течение 30 дней после регистрации.</p>"


def admin_dsn(dbname: str) -> str:
    return f"postgresql://{quote(getpass.getuser())}@/{dbname}?host={quote(SOCKET_DIR, safe='/')}"


def write_secret(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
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


class _Chunks(httpx.AsyncByteStream):
    def __init__(self, data: bytes) -> None:
        self.data = data

    async def __aiter__(self):
        yield self.data

    async def aclose(self) -> None:
        pass


class _OfferPage(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, stream=_Chunks(OFFER_PAGE.encode()))


class _PublicResolver:
    async def resolve(self, host: str) -> list[str]:
        return ["93.184.216.34"]


async def seed_finding(sessionmaker, owner_id: uuid.UUID, holder_id: uuid.UUID, artifact_dir: Path) -> None:
    """Страница оффера → доказательство от сервера → карточка находки: как в работе агента-искателя."""
    storage = ArtifactStorage(artifact_dir, trusted_model_safe_producers=[PRODUCER])
    tools = ToolService(sessionmaker, storage=storage, producer_id=PRODUCER, resolver=_PublicResolver(), transport=_OfferPage())
    run = await start_run(
        sessionmaker, goal="Найти бесплатные кредиты (стенд)", owner_id=owner_id, holder_id=holder_id, prepare_dispatch=False,
        capabilities=("tools.fetch",),
    )
    fetched = await tools.fetch(
        auth=auth_of(run, "tools.fetch"), run_token=run.run_token, command_id=uuid.uuid4(), url="https://acme.example/free", max_chars=4000
    )
    draft = {
        "terms": {
            "service_id": "acme", "service_name": "Acme", "canonical_url": "https://acme.example/free", "offer_kind": "llm",
            "description": "Кредиты новым аккаунтам", "amounts": [{"amount": "80", "unit": "usd", "period": "once"}],
        },
        "profile_ref": str(uuid.uuid4()), "evidence_ids": fetched.evidence_ids, "credentials_in_post": False,
    }
    async with transaction(sessionmaker) as session:
        await findings.ingest_finding(session, owner_id=owner_id, task_id=uuid.UUID(run.task_id), draft=draft)


async def seed(url: str, owner_id: uuid.UUID, csrf_key: bytes, password: str, artifact_dir: Path) -> None:
    engine = make_engine(url)
    sessionmaker = make_sessionmaker(engine)
    try:
        async with transaction(sessionmaker) as session:
            await OwnerSessions(sessionmaker, owner_id=owner_id, csrf_key=csrf_key).set_password(session, password)
        run = await start_run(sessionmaker, goal="Синтетическая задача стенда", capabilities=("llm.paid", "llm.free"))
        calls = [
            lambda request: httpx.Response(200, json=completion(100, 20)),  # успех в пределах оценки
            lambda request: httpx.Response(200, json=completion(None, None)),  # ответ без usage — неопределённый
            _timeout,  # обрыв после отправки — неопределённый
            lambda request: httpx.Response(200, json=completion(1_000, 200)),  # расход выше границы резерва — блокировка
        ]
        for handler in calls:
            gateway = Gateway(sessionmaker, StaticSources(source_of(paid_spec())), transport=Upstream(handler).transport())
            try:
                await gateway.chat(
                    auth=auth_of(run, "llm.paid", "llm.free"), run_token=run.run_token, raw_body=chat_body(),
                    idempotency_key=uuid.uuid4(), correlation_id="stand",
                )
            except SwarmError as exc:
                print(f"вызов закончился отказом: {exc.code.value}")
            finally:
                await gateway.registry.wait_idle(5)
                await gateway.aclose()
        await seed_finding(sessionmaker, owner_id, run.holder_id, artifact_dir)
    finally:
        await engine.dispose()


def _timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("тишина")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dir", default="/tmp/swarmdeck-stand", help="каталог стенда (создаётся с правами 700)")
    args = parser.parse_args()

    stand = Path(args.dir)
    stand.mkdir(mode=0o700, parents=True, exist_ok=True)
    stand.chmod(0o700)
    app_password = secrets.token_urlsafe(24)
    owner_password = secrets.token_urlsafe(14)
    owner_id = uuid.uuid4()
    csrf = secrets.token_hex(32)

    prepare_database(app_password)
    url = f"postgresql+asyncpg://{APP_ROLE}:{quote(app_password, safe='')}@127.0.0.1:5432/{DB_NAME}"
    artifacts = stand / "artifacts"
    shutil.rmtree(artifacts, ignore_errors=True)
    asyncio.run(seed(url, owner_id, csrf.encode(), owner_password, artifacts))

    write_secret(stand / "csrf.key", csrf)
    write_secret(stand / "feed.key", secrets.token_hex(32))
    write_secret(stand / "owner-password", owner_password)
    write_secret(
        stand / "env.sh",
        f"export SWARMDECK_DATABASE_URL='{url}'\n"
        f"export SWARMDECK_OWNER_ID='{owner_id}'\n"
        f"export SWARMDECK_CSRF_KEY_FILE='{stand / 'csrf.key'}'\n"
        f"export SWARMDECK_FEED_KEY_FILE='{stand / 'feed.key'}'\n"
        f"export SWARMDECK_ARTIFACT_DIR='{artifacts}'\n"
        f"export SWARMDECK_TOOLS_PRODUCER_ID='{PRODUCER}'\n",
    )
    print(f"стенд готов: {stand}/env.sh; пароль владельца — в {stand}/owner-password")


if __name__ == "__main__":
    main()
