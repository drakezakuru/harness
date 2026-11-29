"""L10-SMALL-POOL: /healthz показывает метрики пула малых агентов, когда пул подключён."""

import asyncio

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import DenyAllAuthenticator
from swarmdeck.services.small_pool import HostSample, PoolConfig, SmallAgentPool

pytestmark = pytest.mark.pg


def probe():
    return HostSample(ram_available_bytes=4 * 1024**3, ram_total_bytes=8 * 1024**3, load1=0.2, cpu_count=4, process_rss_bytes=120 * 1024**2)


async def test_healthz_reports_pool_metrics(sessionmaker):
    pool = SmallAgentPool(PoolConfig(small_max=30, roy_reserve=2), probe=probe)
    app = create_app(sessionmaker, DenyAllAuthenticator(), small_pool=pool)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        response = await client.get("/healthz")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    m = body["small_pool"]
    assert m["small_max"] == 30 and m["roy_reserve"] == 2
    assert m["running"] == 0 and m["queued"] == 0 and m["rejected"] == 0
    assert m["wait_p50_ms"] is None and m["wait_p95_ms"] is None
    assert m["ram_available_bytes"] == 4 * 1024**3
    assert response.headers["cache-control"] == "no-store"
    await pool.aclose()


async def test_healthz_shows_queued_and_running(sessionmaker):
    pool = SmallAgentPool(PoolConfig(small_max=1, roy_reserve=0), probe=probe)
    release = asyncio.Event()

    async def work():
        await release.wait()

    running = pool.submit("small", work)
    queued = pool.submit("small", work)
    await asyncio.sleep(0)
    app = create_app(sessionmaker, DenyAllAuthenticator(), small_pool=pool)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        response = await client.get("/healthz")
    m = response.json()["small_pool"]
    assert m["running"] == 1 and m["queued"] == 1
    release.set()
    await asyncio.gather(running, queued)
    await pool.aclose()
