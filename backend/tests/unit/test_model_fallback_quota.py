"""L8-QUOTA-CLASS: квота/авторизация в хвосте лога → другой провайдер, без ретрая той же модели."""

import os

from test_model_fallback import FakeApi, active_job, config

from swarmdeck.services.model_fallback import ModelDecision, decide_after_exit
from swarmdeck.services.roy_worker import WorkerLimits
from swarmdeck.services.roy_worker_fallback import ModelFallbackWorker

QUOTA_TAIL = "Error code: 429 - {'error': {'code': 'insufficient_quota', 'message': 'You exceeded your current quota'}}"
AUTH_TAIL = "Error code: 401 - {'error': {'message': 'Incorrect API key provided', 'type': 'invalid_request_error'}}"


def test_quota_falls_back_to_another_provider_and_skips_the_same_one():
    chain = ["own/alpha", "own/beta", "fig3/gamma"]
    assert decide_after_exit("own/alpha", chain, QUOTA_TAIL) == ModelDecision(
        "fig3/gamma", "fallback", "quota_exhausted"
    )


def test_auth_falls_back_to_another_provider_and_skips_the_same_one():
    chain = ["own/alpha", "own/beta", "fig3/gamma"]
    assert decide_after_exit("own/alpha", chain, AUTH_TAIL) == ModelDecision(
        "fig3/gamma", "fallback", "auth_invalid"
    )


def test_quota_never_retries_the_same_model_even_with_retries_left():
    for tail, reason in ((QUOTA_TAIL, "quota_exhausted"), (AUTH_TAIL, "auth_invalid")):
        # запасных нет и все запасные того же провайдера — give_up, а не retry
        assert decide_after_exit("own/alpha", [], tail, restarts=0) == ModelDecision(None, "give_up", reason)
        assert decide_after_exit("own/alpha", ["own/beta"], tail, restarts=0) == ModelDecision(None, "give_up", reason)
        assert decide_after_exit("own/alpha", ["own/beta"], tail, restarts=5) == ModelDecision(None, "give_up", reason)


def test_bare_model_names_have_unknown_provider_and_next_model_is_allowed():
    assert decide_after_exit("alpha", ["alpha", "beta"], QUOTA_TAIL) == ModelDecision(
        "beta", "fallback", "quota_exhausted"
    )


def test_model_not_found_behaviour_is_unchanged():
    assert decide_after_exit("alpha", [], "404 model not found", restarts=0) == ModelDecision(
        "alpha", "retry", "no_fallback_configured"
    )
    assert decide_after_exit("alpha", ["beta"], "404 model not found") == ModelDecision(
        "beta", "fallback", "model_not_found"
    )


def test_plain_rate_limit_and_other_failures_do_not_switch_provider():
    assert decide_after_exit("own/alpha", ["fig3/gamma"], "429 rate limit exceeded") == ModelDecision(
        None, "give_up", "not_model_error"
    )
    assert decide_after_exit("own/alpha", ["fig3/gamma"], "connection reset by peer") == ModelDecision(
        None, "give_up", "not_model_error"
    )


# ---- worker: перезапуск только на другой провайдер ------------------------------------------------------


def worker_of(tmp_path, launched, chain):
    async def chain_loader():
        return chain

    api = FakeApi()
    worker = ModelFallbackWorker(
        config(tmp_path),
        api=api,
        limits=WorkerLimits(ram_per_agent_mb=512, ram_reserve_mb=128),
        launcher=lambda job: launched.append(job.model) or (os.getpid(), False),
        chain_loader=chain_loader,
    )
    return worker, api


async def test_worker_restarts_on_another_provider_when_quota_is_exhausted(tmp_path):
    launched = []
    worker, api = worker_of(tmp_path, launched, ["own/alpha", "own/beta", "fig3/gamma"])
    job = active_job(tmp_path, model="own/alpha", log=QUOTA_TAIL)
    worker.active[job.job_id] = job

    await worker._fail(api, job, "exit_without_report")

    assert launched == ["fig3/gamma"] and job.model == "fig3/gamma"
    assert job.restarts == 0  # переход по цепочке не тратит бюджет watchdog


async def test_worker_never_restarts_same_provider_on_quota_or_auth(tmp_path):
    for tail in (QUOTA_TAIL, AUTH_TAIL):
        launched = []
        worker, api = worker_of(tmp_path, launched, ["own/alpha", "own/beta"])
        job = active_job(tmp_path, model="own/alpha", log=tail)
        worker.active[job.job_id] = job

        await worker._fail(api, job, "exit_without_report")

        assert launched == []  # ни той же модели, ни другого ключа того же провайдера
        assert any(call[0] == "fail" for call in api.calls)
