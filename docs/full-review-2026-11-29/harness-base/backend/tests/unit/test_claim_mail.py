"""Читатель apimail: извлечение кода/ссылки, настройка из окружения, опрос на моке httpx (без сети и БД)."""

import stat

import httpx
import pytest

from swarmdeck.config import ConfigError
from swarmdeck.services import claim_mail
from swarmdeck.wire.errors import ErrorCode, SwarmError

BASE = "https://apimail.test"
KEY_FILE = "/etc/swarmdeck/secrets/apimail.key"


def _cfg(tmp_path, env_extra=None, *, key=b"k" * 16):
    """Конфиг с ключом во временном файле 600; значение ключа в тесте синтетическое."""
    path = tmp_path / "apimail.key"
    path.write_bytes(key)
    path.chmod(0o600)
    env = {"SWARMDECK_APIMAIL_KEY_FILE": str(path), "SWARMDECK_APIMAIL_BASE": BASE}
    env.update(env_extra or {})
    return claim_mail.load_config(env)


def test_extract_code():
    assert claim_mail.extract_code("Ваш код 482913, введите его") == "482913"
    assert claim_mail.extract_code("код: 1234") == "1234"
    assert claim_mail.extract_code("12345678") == "12345678"
    assert claim_mail.extract_code("нет кода") is None
    assert claim_mail.extract_code("123") is None  # короче 4 — не код
    assert claim_mail.extract_code("123456789") is None  # длиннее 8 — часть другого числа
    assert claim_mail.extract_code("заказ 12345678901, код 4455") == "4455"


def test_extract_confirm_link():
    text = "Подтвердите почту: https://acme.example.com/confirm?token=abc123&x=1, и дальше текст."
    assert claim_mail.extract_confirm_link(text) == "https://acme.example.com/confirm?token=abc123&x=1"
    assert claim_mail.extract_confirm_link("просто ссылка https://example.com/about") is None
    assert claim_mail.extract_confirm_link("verify: https://x.example.com/verify/e5") == "https://x.example.com/verify/e5"


def test_load_config_missing_file_is_honest_not_configured(tmp_path):
    env = {"SWARMDECK_APIMAIL_KEY_FILE": str(tmp_path / "нет.key"), "SWARMDECK_APIMAIL_BASE": BASE}
    with pytest.raises(SwarmError) as exc:
        claim_mail.load_config(env)
    assert exc.value.code == ErrorCode.dependency_unavailable
    assert claim_mail.is_configured(env) is False


def test_load_config_requires_600(tmp_path):
    path = tmp_path / "apimail.key"
    path.write_bytes(b"k" * 16)
    path.chmod(0o644)
    with pytest.raises(ConfigError):
        claim_mail.load_config({"SWARMDECK_APIMAIL_KEY_FILE": str(path), "SWARMDECK_APIMAIL_BASE": BASE})
    path.chmod(0o600)
    cfg = claim_mail.load_config(
        {
            "SWARMDECK_APIMAIL_KEY_FILE": str(path),
            "SWARMDECK_APIMAIL_BASE": BASE + "/",
            "SWARMDECK_APIMAIL_AUTH_HEADER": "X-Custom",
            "SWARMDECK_APIMAIL_TIMEOUT_S": "30",
            "SWARMDECK_APIMAIL_POLL_S": "1.5",
        }
    )
    assert cfg.base == BASE and cfg.auth_header == "X-Custom" and cfg.timeout_s == 30 and cfg.poll_s == 1.5
    assert claim_mail.is_configured({"SWARMDECK_APIMAIL_KEY_FILE": str(path)}) is True


def test_load_config_rejects_userinfo_in_base(tmp_path):
    path = tmp_path / "apimail.key"
    path.write_bytes(b"k" * 16)
    path.chmod(0o600)
    with pytest.raises(ConfigError):
        claim_mail.load_config(
            {"SWARMDECK_APIMAIL_KEY_FILE": str(path), "SWARMDECK_APIMAIL_BASE": "https://user:pw@apimail.test"}
        )


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_fetch_messages_sends_auth_header_and_params(tmp_path):
    cfg = _cfg(tmp_path)
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = str(request.url)
        seen["auth"] = request.headers.get("x-admin-key", "")
        return httpx.Response(
            200,
            json={"mails": [{"id": "m1", "subject": "Код", "from": "n@acme.example", "date": "2026-10-16T10:00:00Z", "text": "Ваш код 123456"}]},
        )

    messages = await claim_mail.fetch_messages(cfg, "bot1@drakezakuru.com", client=_client(handler))
    assert len(messages) == 1 and messages[0].mail_id == "m1"
    assert seen["path"].startswith(f"{BASE}/admin/mails?") and "address=bot1%40drakezakuru.com" in seen["path"]
    assert seen["auth"] == cfg.key  # ключ ушёл ТОЛЬКО в свой API заголовком


async def test_fetch_messages_tolerates_list_payload_and_alt_keys(tmp_path):
    cfg = _cfg(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"uid": "m9", "sender": "a@b.c", "body": "ссылка https://s.example/verify/1"}])

    messages = await claim_mail.fetch_messages(cfg, "bot@drakezakuru.com", client=_client(handler))
    assert messages[0].mail_id == "m9" and "verify" in messages[0].text


async def test_fetch_messages_http_errors(tmp_path):
    cfg = _cfg(tmp_path)

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as client:
        with pytest.raises(SwarmError) as exc:
            await claim_mail.fetch_messages(cfg, "a@drakezakuru.com", client=client)
    assert exc.value.code == ErrorCode.dependency_unavailable

    def not_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="тихо")

    with pytest.raises(SwarmError):
        await claim_mail.fetch_messages(cfg, "a@drakezakuru.com", client=_client(not_json))

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("нет сети")

    with pytest.raises(SwarmError) as exc2:
        await claim_mail.fetch_messages(cfg, "a@drakezakuru.com", client=_client(down))
    assert exc2.value.code == ErrorCode.dependency_unavailable


async def test_wait_code_polls_until_mail_with_code(tmp_path):
    cfg = _cfg(tmp_path)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(200, json={"mails": []})
        return httpx.Response(
            200, json={"mails": [{"id": "m2", "subject": "Подтверждение", "date": "2026-10-16T10:00:00Z", "text": "код 778899"}]}
        )

    match = await claim_mail.wait_code(
        "bot@drakezakuru.com", cfg=cfg, timeout_s=5, interval_s=0.01, client=_client(handler)
    )
    assert match.code == "778899" and match.mail_id == "m2" and calls["n"] == 3


async def test_wait_code_returns_link(tmp_path):
    cfg = _cfg(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"mails": [{"id": "m3", "subject": "Welcome", "text": "Жми https://app.example.com/confirm?token=z9"}]}
        )

    match = await claim_mail.wait_code("b@drakezakuru.com", cfg=cfg, timeout_s=2, interval_s=0.01, client=_client(handler))
    assert match.code is None and match.link == "https://app.example.com/confirm?token=z9"


async def test_wait_code_skips_mail_older_than_since(tmp_path):
    from datetime import UTC, datetime

    cfg = _cfg(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"mails": [{"id": "old", "date": "2026-10-16T09:00:00Z", "text": "код 1111"}]}
        )

    with pytest.raises(SwarmError) as exc:
        await claim_mail.wait_code(
            "b@drakezakuru.com", cfg=cfg, timeout_s=0.05, interval_s=0.01,
            since=datetime(2026, 10, 16, 10, 0, tzinfo=UTC), client=_client(handler),
        )
    assert exc.value.code == ErrorCode.resource_wait


async def test_wait_code_timeout_is_honest(tmp_path):
    cfg = _cfg(tmp_path)
    client = _client(lambda r: httpx.Response(200, json={"mails": []}))
    with pytest.raises(SwarmError) as exc:
        await claim_mail.wait_code("b@drakezakuru.com", cfg=cfg, timeout_s=0.05, interval_s=0.01, client=client)
    assert exc.value.code == ErrorCode.resource_wait


def test_secret_file_perms_helpers(tmp_path):
    # файл с правами не 600 не читается молча — это чинится, а не проглатывается
    path = tmp_path / "k.key"
    path.write_bytes(b"x" * 16)
    path.chmod(0o640)
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    with pytest.raises(ConfigError):
        claim_mail.load_config({"SWARMDECK_APIMAIL_KEY_FILE": str(path)})
