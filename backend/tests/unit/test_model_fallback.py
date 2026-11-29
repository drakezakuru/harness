"""P32: fallback моделей — цепочка из настроек, детект 404 и перезапуск worker'а."""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest

from swarmdeck.api.routes import roy_model_chain
from swarmdeck.services import model_fallback
from swarmdeck.services.model_fallback import (
    ModelDecision,
    build_chain,
    decide_after_exit,
    fetch_model_chain,
    is_model_error,
    load_configured_models,
    next_model,
    normalize_models,
    read_log_tail,
)
from swarmdeck.services.roy_worker import ActiveJob, WorkerConfig, WorkerLimits
from swarmdeck.services.roy_worker_fallback import ModelFallbackWorker
from swarmdeck.wire.errors import ErrorCode, SwarmError


class _Result:
    def __init__(self, row):
        self._row = row

    def one_or_none(self):
        return self._row


class _Session:
    """Очередь ответов на два SELECT: roy_settings.models, conductor_settings.fallback_models."""

    def __init__(self, rows):
        self.rows = list(rows)
        self.queries = []

    async def execute(self, statement):
        self.queries.append(str(statement))
        return _Result(self.rows.pop(0))


class FakeApi:
    def __init__(self):
        self.calls = []

    async def heartbeat(self, job_id, *, lease_epoch=None, progress=None):
        self.calls.append(("heartbeat", job_id))

    async def complete(self, job_id, *, lease_epoch=None, result=None):
        self.calls.append(("complete", job_id))

    async def fail(self, job_id, *, lease_epoch=None, reason=None, result=None):
        self.calls.append(("fail", job_id, reason))


def config(tmp_path, **kw):
    values = dict(
        api_base="http://127.0.0.1:8000",
        node_name="chi1",
        node_id="11111111-1111-1111-1111-111111111111",
        token_file=None,
        zones=("swarmdeck",),
        work_root=str(tmp_path),
        base_dir=str(tmp_path / "roy-base"),
        dirprefix=str(tmp_path / "roy-"),
        roy_bin=str(tmp_path / "roy"),
        use_cgroups=False,
    )
    values.update(kw)
    return WorkerConfig(**values)


def active_job(tmp_path, *, model="alpha", log="Error: 404 model not found: alpha"):
    directory = tmp_path / "roy-t-aaaa1111"
    directory.mkdir(parents=True, exist_ok=True)
    log_file = directory / "agent.log"
    log_file.write_text(log, encoding="utf-8")
    prompt = directory / "p.prompt"
    prompt.write_text("исходная задача", encoding="utf-8")
    return ActiveJob(
        job_id="aaaa1111",
        title="t",
        zone="swarmdeck",
        model=model,
        role="coder",
        original_prompt="исходная задача",
        agent_name="t-aaaa1111",
        agent_dir=directory,
        prompt_file=prompt,
        log_file=log_file,
        report_file=directory / "REPORT.md",
        pid_file=directory / "roy.pid",
    )


def test_chain_order_comes_from_settings_and_has_no_hardcoded_models():
    assert build_chain("job-model", ["owner-2", "owner-1", "job-model"]) == (
        "job-model",
        "owner-2",
        "owner-1",
    )
    assert next_model(("a", "b", "c"), "a") == "b"
    assert next_model(("a", "b", "c"), "b") == "c"
    assert next_model(("a", "b", "c"), "c") is None
    assert next_model(("a", "b", "c"), "unknown") == "a"
    assert normalize_models([" a ", "", None, "a", "bad name", "b"]) == ["a", "b"]


def test_model_error_is_detected_narrowly():
    for text in (
        "APIError: 404 model not found",
        '{"error":{"code":"model_not_found","message":"x"}}',
        "unknown model: foo",
        "The model `foo` does not exist",
        "404 Not Found: model foo",
        "model is not supported",
        '{"type":"error","error":{"type":"not_found_error","message":"model: claude-x"}}',
        "invalid_model: foo",
    ):
        assert is_model_error(text), text
    for text in (
        "404 page not found",
        "GET /health 404",
        "database connection lost",
        '{"type":"error","error":{"type":"not_found_error","message":"job: x"}}',
        "",
        None,
    ):
        assert not is_model_error(text), text


def test_404_moves_to_the_next_model_and_default_retries_same_model():
    chain = ["alpha", "beta", "gamma"]
    assert decide_after_exit("alpha", chain, "404 model not found") == ModelDecision(
        "beta", "fallback", "model_not_found"
    )
    assert decide_after_exit("beta", chain, "model_not_found") == ModelDecision(
        "gamma", "fallback", "model_not_found"
    )
    # запасных нет — по умолчанию та же модель (один раз), потом сдаёмся
    assert decide_after_exit("alpha", [], "404 model not found", restarts=0) == ModelDecision(
        "alpha", "retry", "no_fallback_configured"
    )
    assert decide_after_exit("alpha", [], "404 model not found", restarts=1) == ModelDecision(
        None, "give_up", "fallback_exhausted"
    )
    # не ошибка модели — поведение worker'а не меняем
    assert decide_after_exit("alpha", chain, "404 page not found") == ModelDecision(
        None, "give_up", "not_model_error"
    )


@pytest.mark.asyncio
async def test_configured_models_read_roy_settings_then_conductor_fallbacks():
    session = _Session([(["owner-1", "owner-2"],), (["owner-3", "owner-1"],)])
    assert await load_configured_models(session) == ["owner-1", "owner-2", "owner-3"]
    assert "roy_settings" in session.queries[0] and "conductor_settings" in session.queries[1]


@pytest.mark.asyncio
async def test_configured_models_degrade_to_empty_on_missing_tables():
    class Broken:
        async def execute(self, _statement):
            raise RuntimeError("no table")

    assert await load_configured_models(Broken()) == []


@pytest.mark.asyncio
async def test_fetch_chain_uses_node_token_endpoint():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        seen["path"] = request.url.path
        return httpx.Response(200, json={"models": ["owner-2", "owner-1"]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await fetch_model_chain("http://127.0.0.1:8000", "node-token", client=client) == [
            "owner-2",
            "owner-1",
        ]
    assert seen == {"auth": "Bearer node-token", "path": "/api/roy/model-chain"}


def test_read_log_tail_never_reads_the_whole_file(tmp_path):
    path = tmp_path / "agent.log"
    path.write_text("x" * 5000 + "404 model not found", encoding="utf-8")
    tail = read_log_tail(path, max_bytes=100)
    assert len(tail) == 100 and "404 model not found" in tail
    assert read_log_tail(tmp_path / "missing.log") == ""


@pytest.mark.asyncio
async def test_worker_requeues_on_404_with_next_model_from_settings(tmp_path):
    api = FakeApi()
    launched = []

    def launcher(job):
        launched.append(job.model)
        return os.getpid(), False

    async def chain_loader():
        return ["alpha", "beta", "gamma"]

    worker = ModelFallbackWorker(
        config(tmp_path),
        api=api,
        limits=WorkerLimits(ram_per_agent_mb=512, ram_reserve_mb=128),
        launcher=launcher,
        chain_loader=chain_loader,
    )
    job = active_job(tmp_path, model="alpha")
    worker.active[job.job_id] = job

    await worker._fail(api, job, "exit_without_report")

    assert launched == ["beta"]
    assert job.model == "beta"
    assert job.restarts == 0  # переход по цепочке не тратит бюджет watchdog
    assert all(call[0] != "fail" for call in api.calls)

    job.log_file.write_text("404: model not found", encoding="utf-8")
    await worker._fail(api, job, "exit_without_report")
    assert launched == ["beta", "gamma"]
    assert job.model == "gamma"


@pytest.mark.asyncio
async def test_worker_retries_same_model_by_default_then_gives_up(tmp_path):
    api = FakeApi()
    launched = []
    worker = ModelFallbackWorker(
        config(tmp_path),
        api=api,
        limits=WorkerLimits(ram_per_agent_mb=512, ram_reserve_mb=128),
        launcher=lambda job: launched.append(job.model) or (os.getpid(), False),
        chain_loader=lambda: asyncio.sleep(0, result=[]),
    )
    job = active_job(tmp_path, model="alpha")
    worker.active[job.job_id] = job

    await worker._fail(api, job, "exit_without_report")
    assert launched == ["alpha"] and job.restarts == 1
    assert all(call[0] != "fail" for call in api.calls)

    await worker._fail(api, job, "exit_without_report")
    assert launched == ["alpha"]
    failed = [call for call in api.calls if call[0] == "fail"]
    assert failed and failed[0][2] == "model_fallback_exhausted"


@pytest.mark.asyncio
async def test_worker_falls_back_on_no_progress_if_log_names_the_model(tmp_path):
    api = FakeApi()
    launched = []
    worker = ModelFallbackWorker(
        config(tmp_path),
        api=api,
        limits=WorkerLimits(ram_per_agent_mb=512, ram_reserve_mb=128),
        launcher=lambda job: launched.append(job.model) or (os.getpid(), False),
        chain_loader=lambda: asyncio.sleep(0, result=["alpha", "beta"]),
    )
    job = active_job(tmp_path, model="alpha", log='{"error":"invalid_model","model":"alpha"}')
    worker.active[job.job_id] = job

    await worker._fail(api, job, "no_progress")

    assert launched == ["beta"] and job.model == "beta"
    assert all(call[0] != "fail" for call in api.calls)


@pytest.mark.asyncio
async def test_worker_keeps_old_behaviour_for_non_model_exit(tmp_path):
    api = FakeApi()
    launched = []
    worker = ModelFallbackWorker(
        config(tmp_path),
        api=api,
        limits=WorkerLimits(ram_per_agent_mb=512, ram_reserve_mb=128),
        launcher=lambda job: launched.append(job.model) or (os.getpid(), False),
        chain_loader=lambda: asyncio.sleep(0, result=["alpha", "beta"]),
    )
    job = active_job(tmp_path, model="alpha", log="process killed by signal")
    worker.active[job.job_id] = job

    await worker._fail(api, job, "exit_without_report")

    assert launched == []
    failed = [call for call in api.calls if call[0] == "fail"]
    assert failed and failed[0][2] == "exit_without_report"


def test_module_exposes_no_hardcoded_default_chain():
    # В коде модуля нет имён моделей: цепочка приходит только из настроек.
    source = open(model_fallback.__file__, encoding="utf-8").read()
    assert "kimi" not in source.lower() and "deepseek" not in source.lower()


@pytest.mark.asyncio
async def test_node_endpoint_returns_owner_order(monkeypatch):
    request = SimpleNamespace(headers={"authorization": "Bearer node-token"})
    session = object()

    @asynccontextmanager
    async def fake_transaction(_sessionmaker):
        yield session

    async def fake_authenticate(_session, token):
        assert _session is session and token == "node-token"
        return object()

    async def fake_models(_session):
        assert _session is session
        return ["owner-2", "owner-1"]

    monkeypatch.setattr(roy_model_chain, "sessionmaker_of", lambda _request: object())
    monkeypatch.setattr(roy_model_chain, "transaction", fake_transaction)
    monkeypatch.setattr(roy_model_chain.nodes, "authenticate", fake_authenticate)
    monkeypatch.setattr(roy_model_chain.model_fallback, "load_configured_models", fake_models)

    assert await roy_model_chain.get_model_chain(request) == {
        "schema_version": "0.2",
        "models": ["owner-2", "owner-1"],
    }


def test_node_endpoint_requires_bearer():
    with pytest.raises(SwarmError) as error:
        roy_model_chain._bearer(SimpleNamespace(headers={}))
    assert error.value.code is ErrorCode.unauthenticated


REGISTRY = {"providers": {
    "zb": {"models": {"sonnet-5.5": {}, "opus": {}}},
    "ds": {"models": {"kimi-k3": {}, "opus": {}}},
}}


def test_chain_is_limited_to_registry_models_and_bare_names_are_completed():
    chain = model_fallback.registry_chain(["zb/sonnet-5.5", "kimi-k3", "flash", "ds/kimi-k3", "opus", "no/such"], REGISTRY)
    # `kimi-k3` достроен до ds/kimi-k3 и повтор убран; `opus` неоднозначен; `flash` и `no/such` неизвестны
    assert chain == ["zb/sonnet-5.5", "ds/kimi-k3"]


def test_chain_is_unchanged_when_there_is_no_registry(monkeypatch, tmp_path):
    monkeypatch.setenv("ROY_MODELS_FILE", str(tmp_path / "нет.json"))
    assert model_fallback.registry_chain(["flash", "pro"]) == ["flash", "pro"]
