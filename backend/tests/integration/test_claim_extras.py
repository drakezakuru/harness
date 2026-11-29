"""Пулы авто-claim: загрузчик прокси из JSON (в т.ч. secret_ref), мост к apimail и капча-солвер с резервом бюджета (PostgreSQL)."""

import socket
import uuid

import httpx
import pytest
from sqlalchemy import func, select

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import ExternalOperation
from swarmdeck.core.models.royal import ProxyNode
from swarmdeck.services import budget_admin, claim_captcha, claim_pipeline
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=97)


@pytest.fixture(autouse=True)
def _public_dns_for_example_domains(monkeypatch):
    def fake_getaddrinfo(host, port, *_args, **_kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port))]

    monkeypatch.setattr(claim_pipeline.socket, "getaddrinfo", fake_getaddrinfo)


async def test_proxy_loader_from_json(sessionmaker):
    entries = [
        {"host": "p1.example.com", "port": 8080, "kind": "http", "country": "US", "secret_ref": "p1.pass", "label": "US-1"},
        {"host": "p2.example.com", "port": 1080, "kind": "socks5"},
    ]
    from swarmdeck.ops import claim_load_proxies as loader

    # предпросмотр ничего не пишет
    report = await loader.load_entries(sessionmaker, loader.parse_entries(entries), apply=False)
    assert report[0].endswith("будет добавлен")
    async with transaction(sessionmaker) as s:
        assert await s.scalar(select(func.count()).select_from(ProxyNode)) == 0

    # применение пишет, пароль попадает только как ИМЯ файла (secret_ref), endpoint — чистый host:port
    report = await loader.load_entries(sessionmaker, loader.parse_entries(entries), apply=True)
    assert "добавлен" in report[0] and "secret_ref: да" in report[0]
    async with transaction(sessionmaker) as s:
        rows = (await s.scalars(select(ProxyNode).order_by(ProxyNode.label))).all()
        assert len(rows) == 2
        by_label = {r.label: r for r in rows}
        assert by_label["US-1"].endpoint == "p1.example.com:8080" and by_label["US-1"].secret_ref == "p1.pass"
        assert by_label["p2.example.com:1080"].secret_ref is None
        assert "@" not in by_label["US-1"].endpoint

    # повторная подача того же файла идемпотентна
    report = await loader.load_entries(sessionmaker, loader.parse_entries(entries), apply=True)
    assert all(line.endswith("уже был") for line in report)

    # пароль в адресе отклоняется той же проверкой, что ждёт живая приёмка (422 на API)
    bad = [{"host": "user:pw@p3.example.com", "port": 8080, "kind": "http"}]
    report = await loader.load_entries(sessionmaker, loader.parse_entries(bad), apply=True)
    assert "отклонён" in report[0]
    async with transaction(sessionmaker) as s:
        assert await s.scalar(select(func.count()).select_from(ProxyNode)) == 2


async def test_set_proxy_secret_ref_rules(sessionmaker):
    async with transaction(sessionmaker) as s:
        view = await claim_pipeline.add_proxy(s, label="A", endpoint="pa.example.com:8080", protocol="http")
        pid = uuid.UUID(view["proxy_id"])
        updated = await claim_pipeline.set_proxy_secret_ref(s, pid, "pa.pass")
        assert updated["secret_ref"] == "pa.pass"
        updated = await claim_pipeline.set_proxy_secret_ref(s, pid, "")  # снятие привязки
        assert updated["secret_ref"] is None
        for bad in ("../etc/passwd", "a/b", ".hidden", "x" * 100):
            with pytest.raises(SwarmError):
                await claim_pipeline.set_proxy_secret_ref(s, pid, bad)
    async with transaction(sessionmaker) as s:
        with pytest.raises(SwarmError) as exc:
            await claim_pipeline.set_proxy_secret_ref(s, uuid.uuid4(), "x.pass")
        assert exc.value.code == ErrorCode.not_found


def _mail_client(payload):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-admin-key")  # ключ apimail передан заголовком
        return httpx.Response(200, json=payload)

    return httpx.MockTransport(handler)


async def test_wait_claim_mail_code_bridge(sessionmaker, tmp_path, monkeypatch):
    key = tmp_path / "apimail.key"
    key.write_bytes(b"m" * 16)  # синтетический ключ
    key.chmod(0o600)
    monkeypatch.setenv("SWARMDECK_APIMAIL_KEY_FILE", str(key))
    monkeypatch.setenv("SWARMDECK_APIMAIL_BASE", "https://apimail.test")

    async with transaction(sessionmaker) as s:
        mail = await claim_pipeline.add_consumable(s, kind="email", label="Box", identifier="bot7@drakezakuru.com", max_uses=3)
        card = await claim_pipeline.add_consumable(s, kind="card", label="Card", identifier="**** 1234", max_uses=1)
        email_id, card_id = uuid.UUID(mail["consumable_id"]), uuid.UUID(card["consumable_id"])

    transport = _mail_client({"mails": [{"id": "m1", "subject": "Код", "text": "код подтверждения 654321"}]})
    async with transaction(sessionmaker) as s:
        found = await claim_pipeline.wait_claim_mail_code(
            s, consumable_id=email_id, timeout_s=2, interval_s=0.01, transport=transport
        )
    assert found["code"] == "654321" and found["address"] == "bot7@drakezakuru.com"

    # не-email расходник — честный отказ по полю
    async with transaction(sessionmaker) as s:
        with pytest.raises(SwarmError) as exc:
            await claim_pipeline.wait_claim_mail_code(s, consumable_id=card_id, timeout_s=1, interval_s=0.01, transport=transport)
        assert exc.value.code == ErrorCode.validation_error

    # файла ключа нет — «почта не настроена», без падения (dependency_unavailable до любого обращения к сети)
    monkeypatch.setenv("SWARMDECK_APIMAIL_KEY_FILE", str(tmp_path / "нет.key"))
    async with transaction(sessionmaker) as s:
        with pytest.raises(SwarmError) as exc2:
            await claim_pipeline.wait_claim_mail_code(s, consumable_id=email_id, timeout_s=1, interval_s=0.01)
        assert exc2.value.code == ErrorCode.dependency_unavailable


async def test_captcha_solve_reserves_consumables_budget(sessionmaker, tmp_path):
    key = tmp_path / "captcha.key"
    key.write_bytes(b"c" * 16)  # синтетический ключ
    key.chmod(0o600)
    cfg = claim_captcha.load_config(
        {"SWARMDECK_CAPTCHA_KEY_FILE": str(key), "SWARMDECK_CAPTCHA_BASE": "https://captcha.test"}
    )

    async with transaction(sessionmaker) as s:
        await budget_admin.set_policy(s, "consumables", expected_revision=1, limit_usd="5", enabled=True)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/createTask":
            return httpx.Response(200, json={"errorId": 0, "taskId": "t-9"})
        return httpx.Response(200, json={"errorId": 0, "status": "ready", "solution": {"token": "tok-1"}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    solution = await claim_captcha.solve(
        sessionmaker, kind="turnstile", website_url="https://s.example", website_key="k1",
        client=client, cfg=cfg,
    )
    assert solution.token == "tok-1"

    # операция и расход записаны в scope consumables, резерв рассчитан
    async with transaction(sessionmaker) as s:
        op = await s.scalar(select(ExternalOperation).where(ExternalOperation.logical_action_key.like("captcha:%")))
        assert op is not None and op.kind == "tool_call" and op.state == "succeeded"
        view = await budget_admin.overview(s)
    scope = next(x for x in view.scopes if x.policy.scope.value == "consumables")
    assert scope.known_cost_usd > 0

    # тот же вызов повторно денег не тратит: слепой повтор отклонён конфликтом (B30)
    with pytest.raises(SwarmError) as exc:
        await claim_captcha.solve(
            sessionmaker, kind="turnstile", website_url="https://s.example", website_key="k1", client=client, cfg=cfg,
        )
    assert exc.value.code == ErrorCode.state_conflict

    # другой сайт — другой вызов; отказ провайдера → стоимость неизвестна (не 0), резерв uncertain
    def refused(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errorId": 1, "errorCode": "ERROR_ZERO_BALANCE"})

    bad_client = httpx.AsyncClient(transport=httpx.MockTransport(refused))
    with pytest.raises(SwarmError):
        await claim_captcha.solve(
            sessionmaker, kind="turnstile", website_url="https://other.example", website_key="k2", client=bad_client, cfg=cfg,
        )
    async with transaction(sessionmaker) as s:
        view = await budget_admin.overview(s)
    scope = next(x for x in view.scopes if x.policy.scope.value == "consumables")
    assert scope.unsettled_bounds_usd > 0  # вторая попытка ждёт сверки владельцем


async def test_captcha_solve_without_key_touches_no_budget(sessionmaker):
    # файла ключа нет (env по умолчанию): «солвер не настроен» до любой записи в бюджет
    with pytest.raises(SwarmError) as exc:
        await claim_captcha.solve(sessionmaker, kind="image", image_b64="aGk=")
    assert exc.value.code == ErrorCode.dependency_unavailable
    async with transaction(sessionmaker) as s:
        n = await s.scalar(
            select(func.count()).select_from(ExternalOperation).where(ExternalOperation.logical_action_key.like("captcha:%"))
        )
        assert n == 0


async def test_api_endpoints_still_reject_credentials_in_endpoint(sessionmaker):
    """Живая приёмка P14: 422 на адрес с логином/паролем и на локальный адрес — поведение не сломано."""
    from swarmdeck.api.app import create_app
    from swarmdeck.api.testing import FixedOwnerAuthenticator

    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        for bad in ("user:pw@proxy.example.com:8080", "127.0.0.1:8080"):
            r = await c.post("/api/v1/royal/proxies", json={"label": "приёмка", "endpoint": bad})
            assert r.status_code == 422
        ok = await c.post("/api/v1/royal/proxies", json={"label": "ok", "endpoint": "ok.example.com:8080"})
        assert ok.status_code == 200
        listing = await c.get("/api/v1/royal/proxies")
        assert listing.status_code == 200 and len(listing.json()["items"]) == 1


def test_parse_endpoint_validates_dns_resolution_and_blocks_private_or_unresolvable_hosts(monkeypatch):
    def resolve_private(host, port, *_a, **_kw):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", port))]

    monkeypatch.setattr(claim_pipeline.socket, "getaddrinfo", resolve_private)
    with pytest.raises(SwarmError) as exc:
        claim_pipeline.parse_endpoint("rebind.example.com:8080")
    assert exc.value.code == ErrorCode.validation_error and exc.value.field_errors[0].code == "private_ip"

    def resolve_fail(host, port, *_a, **_kw):
        raise socket.gaierror("not found")

    monkeypatch.setattr(claim_pipeline.socket, "getaddrinfo", resolve_fail)
    with pytest.raises(SwarmError) as exc2:
        claim_pipeline.parse_endpoint("nxdomain.example.com:8080")
    assert exc2.value.code == ErrorCode.validation_error and exc2.value.field_errors[0].code == "unresolvable_host"

