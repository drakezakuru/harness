"""Адаптер капча-сервиса: сборка задач, опрос результата и ошибки — на моке httpx (без сети и БД)."""

import httpx
import pytest

from swarmdeck.config import ConfigError
from swarmdeck.services import claim_captcha
from swarmdeck.wire.errors import ErrorCode, SwarmError

BASE = "https://captcha.test"


def _cfg(tmp_path, env_extra=None):
    path = tmp_path / "captcha.key"
    path.write_bytes(b"c" * 16)  # синтетический ключ, только для теста
    path.chmod(0o600)
    env = {"SWARMDECK_CAPTCHA_KEY_FILE": str(path), "SWARMDECK_CAPTCHA_BASE": BASE}
    env.update(env_extra or {})
    return claim_captcha.load_config(env)


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_build_task_kinds():
    assert claim_captcha.build_task("image", image_b64="aGk=") == {"type": "ImageToTextTask", "body": "aGk="}
    t = claim_captcha.build_task("hcaptcha", website_url="https://s.example", website_key="k1")
    assert t["type"] == "HCaptchaTaskProxyLess" and t["websiteURL"] == "https://s.example" and t["websiteKey"] == "k1"
    assert claim_captcha.build_task("recaptcha", website_url="u", website_key="k")["type"] == "ReCaptchaV2TaskProxyLess"
    assert claim_captcha.build_task("turnstile", website_url="u", website_key="k")["type"] == "AntiTurnstileTaskProxyLess"
    with pytest.raises(SwarmError):
        claim_captcha.build_task("geetest", website_url="u", website_key="k")
    with pytest.raises(SwarmError):
        claim_captcha.build_task("hcaptcha", website_url="", website_key="k")
    with pytest.raises(SwarmError):
        claim_captcha.build_task("image")


def test_load_config_missing_file_is_honest_not_configured(tmp_path):
    env = {"SWARMDECK_CAPTCHA_KEY_FILE": str(tmp_path / "нет.key")}
    with pytest.raises(SwarmError) as exc:
        claim_captcha.load_config(env)
    assert exc.value.code == ErrorCode.dependency_unavailable
    assert claim_captcha.is_configured(env) is False
    assert claim_captcha.is_configured({}) is False  # файла по умолчанию в тестовом контуре нет


def test_load_config_requires_600_and_valid_base(tmp_path):
    path = tmp_path / "captcha.key"
    path.write_bytes(b"c" * 16)
    path.chmod(0o644)
    with pytest.raises(ConfigError):
        claim_captcha.load_config({"SWARMDECK_CAPTCHA_KEY_FILE": str(path)})
    path.chmod(0o600)
    with pytest.raises(ConfigError):
        claim_captcha.load_config({"SWARMDECK_CAPTCHA_KEY_FILE": str(path), "SWARMDECK_CAPTCHA_BASE": "ftp://x"})
    cfg = claim_captcha.load_config({"SWARMDECK_CAPTCHA_KEY_FILE": str(path), "SWARMDECK_CAPTCHA_BASE": BASE + "/"})
    assert cfg.base == BASE and cfg.timeout_s == claim_captcha.DEFAULT_TIMEOUT_S


async def test_solve_http_happy_path_with_polling(tmp_path):
    cfg = _cfg(tmp_path)
    calls: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json as _json

        body = _json.loads(request.content)
        calls.append((request.url.path, body))
        if request.url.path == "/createTask":
            assert body["clientKey"] == cfg.key  # ключ уходит только в свой сервис
            assert body["task"]["type"] == "AntiTurnstileTaskProxyLess"
            return httpx.Response(200, json={"errorId": 0, "taskId": "t-1"})
        if len(calls) < 4:
            return httpx.Response(200, json={"errorId": 0, "status": "processing"})
        return httpx.Response(200, json={"errorId": 0, "status": "ready", "solution": {"token": "tok-abc"}})

    solution = await claim_captcha.solve_http(
        cfg, kind="turnstile", website_url="https://s.example", website_key="k", interval_s=0.01, client=_client(handler)
    )
    assert solution.token == "tok-abc" and solution.provider_task_id == "t-1"
    assert calls[0][0] == "/createTask" and calls[-1][0] == "/getTaskResult"
    assert calls[-1][1]["taskId"] == "t-1"


async def test_solve_http_image_and_recaptcha_fields(tmp_path):
    cfg = _cfg(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/createTask":
            return httpx.Response(200, json={"errorId": 0, "taskId": "t-2"})
        return httpx.Response(200, json={"errorId": 0, "status": "ready", "solution": {"text": "5682"}})

    solution = await claim_captcha.solve_http(cfg, kind="image", image_b64="aGk=", client=_client(handler))
    assert solution.token == "5682"

    def handler_v2(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/createTask":
            return httpx.Response(200, json={"errorId": 0, "taskId": "t-3"})
        return httpx.Response(200, json={"errorId": 0, "status": "ready", "solution": {"gRecaptchaResponse": "g-token"}})

    solution = await claim_captcha.solve_http(
        cfg, kind="recaptcha", website_url="u", website_key="k", client=_client(handler_v2)
    )
    assert solution.token == "g-token"


async def test_solve_http_provider_refusal_and_failure(tmp_path):
    cfg = _cfg(tmp_path)

    def refused(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errorId": 1, "errorCode": "ERROR_KEY_DOES_NOT_EXIST"})

    with pytest.raises(SwarmError) as exc:
        await claim_captcha.solve_http(cfg, kind="image", image_b64="aGk=", client=_client(refused))
    assert exc.value.code == ErrorCode.dependency_unavailable
    assert cfg.key not in str(exc.value)  # текст ошибки не тащит секрет

    def failed(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/createTask":
            return httpx.Response(200, json={"errorId": 0, "taskId": "t-4"})
        return httpx.Response(200, json={"errorId": 0, "status": "failed"})

    with pytest.raises(SwarmError):
        await claim_captcha.solve_http(cfg, kind="image", image_b64="aGk=", client=_client(failed))


async def test_solve_http_timeout_and_http_errors(tmp_path):
    cfg = _cfg(tmp_path)

    def slow(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/createTask":
            return httpx.Response(200, json={"errorId": 0, "taskId": "t-5"})
        return httpx.Response(200, json={"errorId": 0, "status": "processing"})

    with pytest.raises(SwarmError) as exc:
        await claim_captcha.solve_http(cfg, kind="image", image_b64="aGk=", timeout_s=0.05, interval_s=0.01, client=_client(slow))
    assert exc.value.code == ErrorCode.resource_wait

    def bad_status(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502)

    with pytest.raises(SwarmError):
        await claim_captcha.solve_http(cfg, kind="image", image_b64="aGk=", client=_client(bad_status))

    def no_task_id(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errorId": 0})

    with pytest.raises(SwarmError):
        await claim_captcha.solve_http(cfg, kind="image", image_b64="aGk=", client=_client(no_task_id))


def test_price_table_covers_all_kinds():
    assert set(claim_captcha.PRICE_USD) == {"image", "hcaptcha", "recaptcha", "turnstile"}
