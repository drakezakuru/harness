"""Страница, которую собирает скрипт, помечается: агент по fetch увидит пустую оболочку и должен идти через браузер (PostgreSQL)."""

import uuid

import httpx
import pytest
from test_agent_runtime import PRODUCER, Chunks, Resolver

from swarmdeck.agents.service_port import ServicePort
from swarmdeck.services.artifacts import ArtifactStorage
from swarmdeck.services.tools import ToolService
from swarmdeck.testing.runs import start_run

pytestmark = pytest.mark.pg
CAPS = ("task.control", "tools.fetch", "llm.free")
SHELL = ("<html><head>" + "<script>var a=1;</script>" * 400 + "</head><body><div id='root'></div></body></html>").encode()
ARTICLE = ("<html><body><p>" + "Бесплатные кредиты для новых аккаунтов. " * 30 + "</p></body></html>").encode()


class Site(httpx.AsyncBaseTransport):
    def __init__(self, body):
        self.body = body

    async def handle_async_request(self, request):
        return httpx.Response(200, headers={"content-type": "text/html"}, stream=Chunks(self.body))


def port_for(run, sessionmaker, tmp_path, body):
    storage = ArtifactStorage(tmp_path / "blobs", trusted_model_safe_producers=[PRODUCER])
    tools = ToolService(sessionmaker, storage=storage, producer_id=PRODUCER, resolver=Resolver(), transport=Site(body))
    return ServicePort(
        sessionmaker, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id), run_token=run.run_token, owner_id=run.owner_id,
        capabilities=CAPS, chat_fn=None, storage=storage, producer_id=PRODUCER, tools=tools,
    )


async def test_a_script_rendered_shell_is_flagged(sessionmaker, tmp_path):
    run = await start_run(sessionmaker, capabilities=CAPS)
    assert "js_page_suspected" in (await port_for(run, sessionmaker, tmp_path, SHELL).fetch("https://site.example/", 4000)).limitations


async def test_a_normal_article_is_not_flagged(sessionmaker, tmp_path):
    run = await start_run(sessionmaker, capabilities=CAPS)
    assert "js_page_suspected" not in (await port_for(run, sessionmaker, tmp_path, ARTICLE).fetch("https://site.example/a", 4000)).limitations
