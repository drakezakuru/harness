"""L9-HERMES-DELIVERY: durable-доставка тревог роя — состояния, маркер дубля, флуд-контроль, лимит попыток, срок, мягкая миграция (PostgreSQL)."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.bot.delivery import DeliveryWorker
from swarmdeck.bot.transport import TelegramApi
from swarmdeck.core.db import transaction
from swarmdeck.core.models.royal import SwarmAlert
from swarmdeck.services import hermes_delivery
from swarmdeck.testing.telegram import OWNER_CHAT, TOKEN, Telegram
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=97)
T0 = datetime(2026, 11, 21, 12, 0, 0, tzinfo=UTC)


async def make_alert(sessionmaker, *, body="Задача в карантине", kind="quarantine", key=None, at=T0):
    """Создаёт обязательство с детерминированными метками времени вокруг `at`.

    Тесты передают `at` в `claim()`, поэтому колонки, участвующие в фильтре due/срока,
    обязаны быть привязаны к тому же часу: иначе `now()` сервера (2026-11-22) уводит
    `next_attempt_at` вперёд от инъецированного T0 (2026-11-21) и obligation не берётся.
    """
    alert_id = uuid.uuid4()
    async with transaction(sessionmaker) as s:
        s.add(
            SwarmAlert(
                id=alert_id,
                kind=kind,
                key=key or str(uuid.uuid4()),
                text=body,
                created_at=at,
                next_attempt_at=at,
                expires_at=at + timedelta(days=2),
            )
        )
    return alert_id


async def row_of(owner_sessionmaker, alert_id):
    async with transaction(owner_sessionmaker) as s:
        return (
            await s.execute(
                text("SELECT delivery_state, attempt_no, maybe_duplicate, last_error, sent_at, next_attempt_at FROM swarm_alerts WHERE id = :id"),
                {"id": alert_id},
            )
        ).one()


async def test_claim_attempting_delivered_is_final(sessionmaker, owner_sessionmaker):
    alert_id = await make_alert(sessionmaker)
    async with transaction(sessionmaker) as s:
        claimed = await hermes_delivery.claim(s, at=T0)
    assert [(c.alert_id, c.attempt_no, c.maybe_duplicate) for c in claimed] == [(alert_id, 1, False)]
    state, attempt_no, dup, err, sent_at, _ = await row_of(owner_sessionmaker, alert_id)
    assert (state, attempt_no, dup, err, sent_at) == ("attempting", 1, False, None, None)
    async with transaction(sessionmaker) as s:
        assert await hermes_delivery.claim(s, at=T0) == []  # обязательство уже в работе
        await hermes_delivery.mark_delivered(s, alert_id, at=T0)
        await hermes_delivery.mark_delivered(s, alert_id, at=T0)  # повторное подтверждение безопасно
    state, _, _, _, sent_at, _ = await row_of(owner_sessionmaker, alert_id)
    assert state == "delivered" and sent_at is not None  # sent_at сохранён для старых читателей
    async with transaction(sessionmaker) as s:
        assert await hermes_delivery.claim(s, at=T0 + timedelta(days=1)) == []


async def test_concurrent_claims_never_hand_the_same_obligation_to_two_workers(sessionmaker, owner_sessionmaker):
    """Два воркера не должны получить одно и то же обязательство: SKIP LOCKED + claiming UPDATE.

    Это тот самый путь, который даёт дубль в Telegram, если гонка между select и update
    не закрыта: первый воркер держит строку в attempting, второй обязан её пропустить.
    """
    alert_id = await make_alert(sessionmaker)
    async with transaction(sessionmaker) as first:
        first_claimed = await hermes_delivery.claim(first, at=T0)
        assert [c.alert_id for c in first_claimed] == [alert_id]
        assert first.in_transaction()  # блокировка удерживается до commit
        async with transaction(sessionmaker) as second:
            second_claimed = await hermes_delivery.claim(second, at=T0)
    assert second_claimed == []  # вторая транзакция не получила уже взятое обязательство
    state, attempt_no, _, _, _, _ = await row_of(owner_sessionmaker, alert_id)
    assert (state, attempt_no) == ("attempting", 1)
    async with transaction(sessionmaker) as s:
        assert [c.alert_id for c in await hermes_delivery.claim(s, at=T0)] == []


async def test_failed_attempt_backs_off_and_retry_is_marked_duplicate(sessionmaker, owner_sessionmaker):
    alert_id = await make_alert(sessionmaker)
    async with transaction(sessionmaker) as s:
        await hermes_delivery.claim(s, at=T0)
        state = await hermes_delivery.mark_failed_attempt(s, alert_id, error_code="rate_limited", retry_after_seconds=30, at=T0)
    assert state == "pending"
    _, attempt_no, _, err, _, next_at = await row_of(owner_sessionmaker, alert_id)
    assert attempt_no == 1 and err == "rate_limited"
    assert next_at >= T0 + timedelta(seconds=30)  # флуд-контроль: не раньше retry_after
    async with transaction(sessionmaker) as s:
        assert await hermes_delivery.claim(s, at=T0 + timedelta(seconds=10)) == []
        claimed = await hermes_delivery.claim(s, at=T0 + timedelta(seconds=31))
    assert [(c.alert_id, c.attempt_no, c.maybe_duplicate) for c in claimed] == [(alert_id, 2, True)]


async def test_backoff_without_retry_after_is_not_instant(sessionmaker, owner_sessionmaker):
    alert_id = await make_alert(sessionmaker)
    async with transaction(sessionmaker) as s:
        await hermes_delivery.claim(s, at=T0)
        await hermes_delivery.mark_failed_attempt(s, alert_id, error_code="http_500", at=T0)
    _, _, _, _, _, next_at = await row_of(owner_sessionmaker, alert_id)
    assert next_at >= T0 + timedelta(seconds=hermes_delivery.BACKOFF_SECONDS[0])
    async with transaction(sessionmaker) as s:
        assert await hermes_delivery.claim(s, at=T0) == []


async def test_exhausted_attempts_are_visible_failed_not_silence(sessionmaker, owner_sessionmaker):
    alert_id = await make_alert(sessionmaker)
    at = T0
    for attempt in range(1, hermes_delivery.MAX_ATTEMPTS + 1):
        async with transaction(sessionmaker) as s:
            claimed = await hermes_delivery.claim(s, at=at)
            assert [c.attempt_no for c in claimed] == [attempt]
            state = await hermes_delivery.mark_failed_attempt(s, alert_id, error_code="http_500", at=at)
        assert state == ("failed" if attempt == hermes_delivery.MAX_ATTEMPTS else "pending")
        at += timedelta(seconds=hermes_delivery.BACKOFF_SECONDS[-1] + 1)
    state, attempt_no, _, err, sent_at, _ = await row_of(owner_sessionmaker, alert_id)
    assert (state, attempt_no, err, sent_at) == ("failed", hermes_delivery.MAX_ATTEMPTS, "http_500", None)
    async with transaction(sessionmaker) as s:
        assert await hermes_delivery.claim(s, at=at + timedelta(days=1)) == []  # исчерпанное не повторяется


async def test_expired_obligation_fails_and_is_never_retried(sessionmaker, owner_sessionmaker):
    alert_id = await make_alert(sessionmaker)
    async with transaction(owner_sessionmaker) as s:
        await s.execute(text("UPDATE swarm_alerts SET expires_at = now() - interval '1 hour' WHERE id = :id"), {"id": alert_id})
    async with transaction(sessionmaker) as s:
        assert await hermes_delivery.claim(s) == []
    state, attempt_no, _, err, _, _ = await row_of(owner_sessionmaker, alert_id)
    assert (state, attempt_no, err) == ("failed", 0, "expired")


async def test_expired_mid_attempt_fails_on_next_failure(sessionmaker, owner_sessionmaker):
    alert_id = await make_alert(sessionmaker)
    async with transaction(sessionmaker) as s:
        await hermes_delivery.claim(s, at=T0)
    async with transaction(owner_sessionmaker) as s:
        await s.execute(text("UPDATE swarm_alerts SET expires_at = :at WHERE id = :id"), {"id": alert_id, "at": T0 + timedelta(seconds=5)})
    async with transaction(sessionmaker) as s:
        state = await hermes_delivery.mark_failed_attempt(s, alert_id, error_code="http_500", at=T0 + timedelta(seconds=10))
    assert state == "failed"


async def test_stale_attempting_recovers_with_duplicate_marker(sessionmaker, owner_sessionmaker):
    alert_id = await make_alert(sessionmaker)
    async with transaction(sessionmaker) as s:
        await hermes_delivery.claim(s, at=T0)  # воркер «умер» после claim, не подтвердив отправку
    later = T0 + timedelta(seconds=hermes_delivery.ATTEMPT_LEASE_SECONDS + 60)
    async with transaction(sessionmaker) as s:
        assert await hermes_delivery.claim(s, at=later) == []  # пауза после возврата: флуд-контроль
        claimed = await hermes_delivery.claim(s, at=later + timedelta(seconds=hermes_delivery.ATTEMPT_LEASE_SECONDS + 1))
    assert [(c.alert_id, c.attempt_no, c.maybe_duplicate) for c in claimed] == [(alert_id, 2, True)]


async def test_stale_attempting_with_exhausted_attempts_becomes_visible_failed(sessionmaker, owner_sessionmaker):
    """Воркер умер на последней попытке: возврат из attempting не должен оставить строку
    вечно pending. Исчерпание попыток обязано стать видимым failed, а не тишиной."""
    alert_id = await make_alert(sessionmaker)
    async with transaction(sessionmaker) as s:
        await hermes_delivery.claim(s, at=T0)
    async with transaction(owner_sessionmaker) as s:
        # симулируем падение воркера ровно на последней попытке
        await s.execute(
            text("UPDATE swarm_alerts SET attempt_no = :n, attempt_started_at = :at WHERE id = :id"),
            {"n": hermes_delivery.MAX_ATTEMPTS, "at": T0, "id": alert_id},
        )
    later = T0 + timedelta(seconds=hermes_delivery.ATTEMPT_LEASE_SECONDS + 1)
    async with transaction(sessionmaker) as s:
        assert await hermes_delivery.claim(s, at=later) == []  # в работу больше не берётся
    state, attempt_no, _, err, _, _ = await row_of(owner_sessionmaker, alert_id)
    assert (state, attempt_no, err) == ("failed", hermes_delivery.MAX_ATTEMPTS, "attempts_exhausted")


async def test_legacy_rows_are_readable_and_never_resent(sessionmaker, owner_sessionmaker):
    sent_id, unsent_id = uuid.uuid4(), uuid.uuid4()
    async with transaction(sessionmaker) as s:
        # Старый стиль записи: только колонки до 0097 (как это делает test_postman и легаси-код).
        await s.execute(
            text("INSERT INTO swarm_alerts (id, kind, key, text, sent_at) VALUES (:id, 'k', :k, 'текст', clock_timestamp())"),
            {"id": sent_id, "k": str(sent_id)},
        )
        await s.execute(
            text("INSERT INTO swarm_alerts (id, kind, key, text) VALUES (:id, 'k', :k, 'текст')"),
            {"id": unsent_id, "k": str(unsent_id)},
        )
    async with transaction(sessionmaker) as s:
        claimed = await hermes_delivery.claim(s)
    assert [c.alert_id for c in claimed] == [unsent_id]  # отправленное по-старому не дублируется
    async with transaction(sessionmaker) as s:
        overview = {item["alert_id"]: item for item in await hermes_delivery.overview(s)}
    assert overview[str(sent_id)]["state"] == "delivered" and overview[str(sent_id)]["sent_at"] is not None
    assert overview[str(unsent_id)]["state"] == "attempting"


async def test_delivered_legacy_row_does_not_keep_global_flood_cooldown(sessionmaker, owner_sessionmaker):
    """Доставленная строка с sent_at не должна держать глобальную паузу флуд-контроля.

    До repairs первый UPDATE claim() переводил такую строку в delivered, но оставлял
    `last_error = 'rate_limited'` с будущим `next_attempt_at`. Глобальный gate в том же
    claim() видел «живую паузу» и молча не брал совсем новые тревоги: доставка терялась
    без видимого failed. Теперь подтверждение снимает причину ошибки.
    """
    sent_id = uuid.uuid4()
    async with transaction(sessionmaker) as s:
        await s.execute(
            text("""
            INSERT INTO swarm_alerts
                (id, kind, key, text, sent_at, delivery_state, last_error, next_attempt_at, expires_at)
            VALUES (:id, 'k', :k, 'уже ушло', clock_timestamp(), 'pending', 'rate_limited',
                    clock_timestamp() + interval '1 day', clock_timestamp() + interval '2 days')
            """),
            {"id": sent_id, "k": str(sent_id)},
        )
    fresh = await make_alert(sessionmaker, at=datetime.now(UTC))
    async with transaction(sessionmaker) as s:
        claimed = await hermes_delivery.claim(s)
    assert [item.alert_id for item in claimed] == [fresh]  # доставленная строка не блокирует очередь
    assert (await row_of(owner_sessionmaker, sent_id))[0] == "delivered"


async def test_delivered_row_with_stale_rate_limit_does_not_hold_global_pause(sessionmaker, owner_sessionmaker):
    """Доставленная строка с застарелым last_error = 'rate_limited' не должна держать
    глобальный флуд-gate. Иначе новые тревоги молча не берутся в работу, а причина
    остаётся на уже доставленном обязательстве, которое отправлять больше нельзя."""
    delivered_id = uuid.uuid4()
    async with transaction(sessionmaker) as s:
        await s.execute(
            text("""
            INSERT INTO swarm_alerts
                (id, kind, key, text, sent_at, delivery_state, last_error, next_attempt_at, expires_at)
            VALUES (:id, 'k', :k, 'ушло', clock_timestamp(), 'delivered', 'rate_limited',
                    clock_timestamp() + interval '1 day', clock_timestamp() + interval '2 days')
            """),
            {"id": delivered_id, "k": str(delivered_id)},
        )
    fresh = await make_alert(sessionmaker, at=datetime.now(UTC))
    async with transaction(sessionmaker) as s:
        claimed = await hermes_delivery.claim(s)
    assert [item.alert_id for item in claimed] == [fresh]
    delivered = await row_of(owner_sessionmaker, delivered_id)
    assert delivered[0] == "delivered" and delivered[3] is None


async def test_mark_delivered_requires_active_attempt(sessionmaker):
    alert_id = await make_alert(sessionmaker)
    async with transaction(sessionmaker) as s:
        with pytest.raises(SwarmError) as exc:
            await hermes_delivery.mark_delivered(s, alert_id)
        assert exc.value.code is ErrorCode.state_conflict
    async with transaction(sessionmaker) as s:
        with pytest.raises(SwarmError) as exc:
            await hermes_delivery.mark_failed_attempt(s, alert_id, error_code="http_500")
        assert exc.value.code is ErrorCode.state_conflict


async def test_panel_sees_all_states_and_duplicate_marker(sessionmaker):
    ok_id = await make_alert(sessionmaker, body="доставлено", key="ok")
    bad_id = await make_alert(sessionmaker, body="сбой", key="bad")
    inflight_id = await make_alert(sessionmaker, body="отправляется", key="inflight")
    expired_id = await make_alert(sessionmaker, body="истекло", key="expired", at=T0 - timedelta(days=3))
    async with transaction(sessionmaker) as s:
        claimed = await hermes_delivery.claim(s, at=T0)
        by_id = {c.alert_id: c for c in claimed}
        await hermes_delivery.mark_delivered(s, ok_id, at=T0)
        await hermes_delivery.mark_failed_attempt(s, bad_id, error_code="rate_limited", retry_after_seconds=30, at=T0)
        await hermes_delivery.mark_failed_attempt(s, inflight_id, error_code="http_500", at=T0)
        assert by_id[bad_id].attempt_no == 1
    async with transaction(sessionmaker) as s:
        # После паузы due обе записи; у inflight более ранний next_attempt_at.
        (retry,) = await hermes_delivery.claim(s, limit=1, at=T0 + timedelta(seconds=30))
        assert retry.alert_id == inflight_id
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.get("/api/v1/royal/alerts/delivery")
    assert resp.status_code == 200
    alerts = {item["alert_id"]: item for item in resp.json()["alerts"]}
    assert alerts[str(ok_id)]["state"] == "delivered"
    assert alerts[str(bad_id)]["state"] == "pending" and alerts[str(bad_id)]["last_error"] == "rate_limited"
    assert alerts[str(inflight_id)]["state"] == "attempting" and alerts[str(inflight_id)]["maybe_duplicate"] is True
    assert alerts[str(expired_id)]["state"] == "failed" and alerts[str(expired_id)]["last_error"] == "expired"
    assert {"state", "attempt_no", "maybe_duplicate", "last_error", "expires_at", "next_attempt_at"} <= set(alerts[str(ok_id)])


async def test_release_unattempted_undoes_claim_without_duplicate_marker(sessionmaker, owner_sessionmaker):
    """Неотправленное обязательство возвращается в pending без ложного маркера дубля и без списания попытки."""
    alert_id = await make_alert(sessionmaker, at=datetime.now(UTC))
    async with transaction(sessionmaker) as s:
        (item,) = await hermes_delivery.claim(s)
        assert item.alert_id == alert_id
    async with transaction(sessionmaker) as s:
        released = await hermes_delivery.release_unattempted(
            s, [item], error_code="rate_limited", retry_after_seconds=30,
        )
    assert released == 1
    state, attempt_no, dup, err, _, next_at = await row_of(owner_sessionmaker, alert_id)
    assert (state, attempt_no, dup, err) == ("pending", 0, False, "rate_limited")
    assert next_at >= datetime.now(UTC) + timedelta(seconds=25)
    async with transaction(sessionmaker) as s:
        assert await hermes_delivery.claim(s) == []  # пауза флуд-контроля соблюдена
    async with transaction(owner_sessionmaker) as s:
        await s.execute(text("UPDATE swarm_alerts SET next_attempt_at = now() - interval '1 second' WHERE id = :id"), {"id": alert_id})
    async with transaction(sessionmaker) as s:
        claimed = await hermes_delivery.claim(s)
    assert [(c.alert_id, c.attempt_no, c.maybe_duplicate) for c in claimed] == [(alert_id, 1, False)]


async def test_flood_releases_second_alert_without_sending_it(sessionmaker, owner_sessionmaker):
    """Telegram 429 на первую тревогу: вторая не отправляется и не помечается дублем, а ждёт retry_after."""
    first = await make_alert(sessionmaker, body="первая", key="flood-1", at=datetime.now(UTC))
    second = await make_alert(sessionmaker, body="вторая", key="flood-2", at=datetime.now(UTC))
    telegram = Telegram()
    telegram.fail["sendMessage"] = httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 30}})
    assert (await worker_for(sessionmaker, telegram).tick()).sent == 0
    async with transaction(owner_sessionmaker) as s:
        rows = (await s.execute(text(
            "SELECT id, delivery_state, attempt_no, maybe_duplicate, last_error, next_attempt_at FROM swarm_alerts"
        ))).all()
    states = {r[0]: r for r in rows}
    failed = [i for i, r in states.items() if r[2] == 1]
    released = [i for i, r in states.items() if r[2] == 0]
    assert len(failed) == 1 and len(released) == 1
    assert states[failed[0]][1:5] == ("pending", 1, False, "rate_limited")
    assert states[released[0]][1:5] == ("pending", 0, False, "rate_limited")
    for alert_id in (failed[0], released[0]):
        assert states[alert_id][5] >= datetime.now(UTC) + timedelta(seconds=25)
    assert len(telegram.sent("sendMessage")) == 1  # вторая тревога вообще не уходила в API
    assert {failed[0], released[0]} == {first, second}


def worker_for(sessionmaker, telegram):
    api = TelegramApi(TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(telegram.handler)))
    return DeliveryWorker(sessionmaker, api, chat_id=OWNER_CHAT, owner_id=OWNER)


async def test_bot_does_not_send_retry_expired_inside_batch(sessionmaker, owner_sessionmaker):
    now = datetime.now(UTC)
    first = await make_alert(sessionmaker, at=now - timedelta(minutes=2))
    retry = await make_alert(sessionmaker, at=now - timedelta(minutes=1))
    async with transaction(owner_sessionmaker) as s:
        await s.execute(text("UPDATE swarm_alerts SET attempt_no = 1 WHERE id = :id"), {"id": retry})
    telegram = Telegram()

    async def handler(request):
        if request.url.path.endswith("/sendMessage") and not telegram.sent("sendMessage"):
            # Time advances while the first HTTP request is in flight, after both rows were claimed.
            async with transaction(owner_sessionmaker) as s:
                await s.execute(text("UPDATE swarm_alerts SET expires_at = clock_timestamp() WHERE id = :id"), {"id": retry})
        return telegram.handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        worker = DeliveryWorker(sessionmaker, TelegramApi(TOKEN, client=client), chat_id=OWNER_CHAT, owner_id=OWNER)
        assert (await worker.tick()).sent == 1
    assert len(telegram.sent("sendMessage")) == 1
    assert (await row_of(owner_sessionmaker, first))[0] == "delivered"
    assert (await row_of(owner_sessionmaker, retry))[:5] == ("failed", 1, True, "expired", None)


async def test_reclaimed_attempt_rejects_stale_ack_failure_and_release(sessionmaker, owner_sessionmaker):
    alert_id = await make_alert(sessionmaker)
    async with transaction(sessionmaker) as s:
        (old,) = await hermes_delivery.claim(s, at=T0)
    delay = timedelta(seconds=hermes_delivery.ATTEMPT_LEASE_SECONDS + 1)
    async with transaction(sessionmaker) as s:
        assert await hermes_delivery.claim(s, at=T0 + delay) == []
    async with transaction(sessionmaker) as s:
        (current,) = await hermes_delivery.claim(s, at=T0 + 2 * delay)
        assert current.attempt_no == 2 and current.maybe_duplicate
        assert await hermes_delivery.prepare_send(s, old, at=T0 + 2 * delay) is None
        assert await hermes_delivery.release_unattempted(
            s, [old], error_code="rate_limited", at=T0 + 2 * delay,
        ) == 0
    for finish, kwargs in ((hermes_delivery.mark_delivered, {}), (hermes_delivery.mark_failed_attempt, {"error_code": "http_500"})):
        with pytest.raises(SwarmError) as error:
            async with transaction(sessionmaker) as s:
                await finish(s, alert_id, attempt_started_at=old.attempt_started_at, at=T0 + 2 * delay, **kwargs)
        assert error.value.code == ErrorCode.state_conflict
    assert (await row_of(owner_sessionmaker, alert_id))[:3] == ("attempting", 2, True)
    async with transaction(sessionmaker) as s:
        await hermes_delivery.mark_delivered(s, alert_id, attempt_started_at=current.attempt_started_at, at=T0 + 2 * delay)
    assert (await row_of(owner_sessionmaker, alert_id))[0] == "delivered"


async def test_bot_total_http_timeout_has_durable_backoff(sessionmaker, owner_sessionmaker, monkeypatch):
    alert_id = await make_alert(sessionmaker, at=datetime.now(UTC))
    telegram = Telegram()
    monkeypatch.setattr(hermes_delivery, "SEND_TIMEOUT_SECONDS", 0.01)

    async def handler(request):
        response = telegram.handler(request)
        if request.url.path.endswith("/sendMessage"):
            await asyncio.sleep(1)
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        worker = DeliveryWorker(sessionmaker, TelegramApi(TOKEN, client=client), chat_id=OWNER_CHAT, owner_id=OWNER)
        assert (await worker.tick()).sent == 0
    assert len(telegram.sent("sendMessage")) == 1
    state, attempt, _, error, sent_at, next_at = await row_of(owner_sessionmaker, alert_id)
    assert (state, attempt, error, sent_at) == ("pending", 1, "timeout", None)
    assert next_at > datetime.now(UTC)


async def test_terminal_429_blocks_new_alert_after_worker_restart(sessionmaker, owner_sessionmaker):
    alert_id = await make_alert(sessionmaker, at=datetime.now(UTC))
    async with transaction(owner_sessionmaker) as s:
        await s.execute(text("UPDATE swarm_alerts SET attempt_no = :n WHERE id = :id"),
                        {"n": hermes_delivery.MAX_ATTEMPTS - 1, "id": alert_id})
    telegram = Telegram()
    telegram.fail["sendMessage"] = httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 600}})
    assert (await worker_for(sessionmaker, telegram).tick()).sent == 0
    state, attempt, _, error, _, pause_until = await row_of(owner_sessionmaker, alert_id)
    assert (state, attempt, error) == ("failed", hermes_delivery.MAX_ATTEMPTS, "rate_limited")
    new_alert = await make_alert(sessionmaker, at=datetime.now(UTC))
    telegram.fail.clear()
    assert (await worker_for(sessionmaker, telegram).tick()).sent == 0
    assert len(telegram.sent("sendMessage")) == 1
    assert (await row_of(owner_sessionmaker, new_alert))[:2] == ("pending", 0)
    async with transaction(sessionmaker) as s:
        assert [item.alert_id for item in await hermes_delivery.claim(s, at=pause_until)] == [new_alert]


async def test_expiring_rate_limited_alert_does_not_clear_queue_cooldown(sessionmaker, owner_sessionmaker):
    blocked = await make_alert(sessionmaker)
    async with transaction(sessionmaker) as s:
        await hermes_delivery.claim(s, at=T0)
        assert await hermes_delivery.mark_failed_attempt(
            s, blocked, error_code="rate_limited", retry_after_seconds=600, at=T0,
        ) == "pending"
    expiry = T0 + timedelta(seconds=30)
    async with transaction(owner_sessionmaker) as s:
        await s.execute(text("UPDATE swarm_alerts SET expires_at = :at WHERE id = :id"), {"at": expiry, "id": blocked})
    new_alert = await make_alert(sessionmaker, at=expiry)
    async with transaction(sessionmaker) as s:
        assert await hermes_delivery.claim(s, at=expiry) == []
    assert (await row_of(owner_sessionmaker, blocked))[0] == "failed"
    async with transaction(sessionmaker) as s:
        assert [item.alert_id for item in await hermes_delivery.claim(s, at=T0 + timedelta(seconds=600))] == [new_alert]


async def test_committed_429_defers_another_workers_existing_claim(sessionmaker, owner_sessionmaker):
    limited_id = await make_alert(sessionmaker, at=T0 - timedelta(seconds=1))
    fresh_id = await make_alert(sessionmaker)
    async with transaction(sessionmaker) as s:
        (limited,) = await hermes_delivery.claim(s, limit=1, at=T0)
        assert limited.alert_id == limited_id
        started = await hermes_delivery.prepare_send(s, limited, at=T0)
        assert started == T0
    async with transaction(sessionmaker) as s:
        (fresh,) = await hermes_delivery.claim(s, at=T0)
        assert fresh.alert_id == fresh_id
    rate_limited_at = T0 + timedelta(seconds=1)
    async with transaction(sessionmaker) as s:
        await hermes_delivery.mark_failed_attempt(
            s, limited_id, error_code="rate_limited", retry_after_seconds=60,
            attempt_started_at=started, at=rate_limited_at,
        )
    async with transaction(sessionmaker) as s:
        assert await hermes_delivery.prepare_send(s, fresh, at=rate_limited_at) is None
    deadline = rate_limited_at + timedelta(seconds=60)
    assert (await row_of(owner_sessionmaker, fresh_id)) == ("pending", 0, False, "rate_limited", None, deadline)
    async with transaction(sessionmaker) as s:
        assert await hermes_delivery.claim(s, at=deadline - timedelta(seconds=1)) == []
        claims = {item.alert_id: item for item in await hermes_delivery.claim(s, at=deadline)}
    assert (claims[fresh_id].attempt_no, claims[fresh_id].maybe_duplicate) == (1, False)


@pytest.mark.parametrize("change", ["expiry", "cooldown"])
async def test_prepare_send_rechecks_gate_after_row_lock_wait(sessionmaker, owner_sessionmaker, change):
    now = datetime.now(UTC)
    alert_id = await make_alert(sessionmaker, at=now)
    limited_id = await make_alert(sessionmaker, at=now + timedelta(seconds=1))
    async with transaction(sessionmaker) as s:
        claims = {item.alert_id: item for item in await hermes_delivery.claim(s, at=now + timedelta(seconds=1))}
    item = claims[alert_id]
    limited = claims[limited_id]

    async with transaction(sessionmaker) as sender:
        sender_pid = await sender.scalar(text("SELECT pg_backend_pid()"))
        async with transaction(owner_sessionmaker) as blocker:
            await blocker.execute(text("SELECT id FROM swarm_alerts WHERE id = :id FOR UPDATE"), {"id": alert_id})
            preparing = asyncio.create_task(hermes_delivery.prepare_send(sender, item))
            try:
                async with asyncio.timeout(5):
                    while True:
                        if await blocker.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": sender_pid}):
                            break
                        await asyncio.sleep(0.01)
                if change == "expiry":
                    await blocker.execute(
                        text("UPDATE swarm_alerts SET expires_at = clock_timestamp() WHERE id = :id"), {"id": alert_id},
                    )
                else:
                    await hermes_delivery.mark_failed_attempt(
                        blocker, limited_id, error_code="rate_limited", retry_after_seconds=60,
                        attempt_started_at=limited.attempt_started_at,
                    )
            except BaseException:
                preparing.cancel()
                await asyncio.gather(preparing, return_exceptions=True)
                raise
        assert await asyncio.wait_for(preparing, timeout=5) is None
    row = await row_of(owner_sessionmaker, alert_id)
    if change == "expiry":
        assert row[:5] == ("failed", 0, False, "expired", None)
    else:
        assert row[:5] == ("pending", 0, False, "rate_limited", None)
        assert row.next_attempt_at == (await row_of(owner_sessionmaker, limited_id)).next_attempt_at


async def test_flood_releases_retry_that_already_has_duplicate_marker(sessionmaker, owner_sessionmaker):
    """Повторная попытка при 429 тоже обязана сниматься с attempting без ложной задержки.

    Раньше `release_unattempted()` отбирал только `maybe_duplicate = false`: вторая тревога
    пакета, у которой маркер дубля выставлен предыдущей неудачной попыткой, оставалась
    `attempting` на весь lease (120 с) и возвращалась в работу только через ~4 минуты,
    хотя отправки по ней не было.
    """
    attempt_at = datetime.now(UTC) - timedelta(minutes=1)
    ids = [
        await make_alert(sessionmaker, body=f"ретрай-{n}", key=f"flood-retry-{n}", at=attempt_at)
        for n in (1, 2)
    ]
    async with transaction(sessionmaker) as s:
        claimed = await hermes_delivery.claim(s, at=attempt_at)
        assert {c.alert_id for c in claimed} == set(ids)
        for item in claimed:
            assert await hermes_delivery.mark_failed_attempt(s, item.alert_id, error_code="http_500", at=attempt_at) == "pending"
    async with transaction(owner_sessionmaker) as s:
        await s.execute(text("UPDATE swarm_alerts SET next_attempt_at = now() - interval '1 second' WHERE id = ANY(:ids)"), {"ids": ids})

    telegram = Telegram()
    telegram.fail["sendMessage"] = httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 30}})
    assert (await worker_for(sessionmaker, telegram).tick()).sent == 0
    async with transaction(owner_sessionmaker) as s:
        rows = {r[0]: r for r in (await s.execute(text(
            "SELECT id, delivery_state, attempt_no, maybe_duplicate, last_error FROM swarm_alerts WHERE id = ANY(:ids)"
        ), {"ids": ids})).all()}
    assert len(telegram.sent("sendMessage")) == 1  # вторая тревога не уходила в Bot API
    attempts = sorted(r[2] for r in rows.values())
    assert attempts == [1, 2]  # у второй попытки откат захвата, у отправленной — списание
    for row in rows.values():
        assert row[1] == "pending" and row[3] is True and row[4] == "rate_limited"


async def test_bot_retry_after_flood_is_marked_as_possible_duplicate(sessionmaker, owner_sessionmaker):
    # Воркер вызывает claim() с серверным now(): обязательство обязано быть живым относительно
    # настоящего момента, иначе оно истечёт до первой попытки (T0 из прошлого — не для этого теста).
    alert_id = await make_alert(sessionmaker, body="Тревога роя о карантине", at=datetime.now(UTC))
    telegram = Telegram()
    telegram.fail["sendMessage"] = httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 30}})
    assert (await worker_for(sessionmaker, telegram).tick()).sent == 0
    state, attempt_no, _, err, _, next_at = await row_of(owner_sessionmaker, alert_id)
    assert (state, attempt_no, err) == ("pending", 1, "rate_limited")
    assert next_at >= datetime.now(UTC) + timedelta(seconds=25)  # retry_after Telegram соблюдён
    assert (await worker_for(sessionmaker, telegram).tick()).sent == 0  # раньше срока не повторяем
    async with transaction(owner_sessionmaker) as s:
        await s.execute(text("UPDATE swarm_alerts SET next_attempt_at = now() - interval '1 second' WHERE id = :id"), {"id": alert_id})
    telegram.fail.clear()
    assert (await worker_for(sessionmaker, telegram).tick()).sent == 1
    texts = [p["text"] for p in telegram.sent("sendMessage")]
    assert len(texts) == 2 and "возможный повтор" in texts[1] and "Тревога роя о карантине" in texts[1]
    state, _, dup, _, sent_at, _ = await row_of(owner_sessionmaker, alert_id)
    assert state == "delivered" and dup is True and sent_at is not None


async def test_bot_exhaustion_is_visible_failed(sessionmaker, owner_sessionmaker):
    # Срок жизни считается от настоящего момента: воркер берёт обязательства по серверному now().
    alert_id = await make_alert(sessionmaker, body="Не доставится", at=datetime.now(UTC))
    telegram = Telegram()
    telegram.fail["sendMessage"] = httpx.Response(500, json={"ok": False})
    for _ in range(hermes_delivery.MAX_ATTEMPTS):
        assert (await worker_for(sessionmaker, telegram).tick()).sent == 0
        async with transaction(owner_sessionmaker) as s:
            await s.execute(text("UPDATE swarm_alerts SET next_attempt_at = now() - interval '1 second' WHERE id = :id AND delivery_state = 'pending'"), {"id": alert_id})
    state, attempt_no, _, err, sent_at, _ = await row_of(owner_sessionmaker, alert_id)
    assert (state, attempt_no, sent_at) == ("failed", hermes_delivery.MAX_ATTEMPTS, None)
    assert err == "http_500"
    assert len(telegram.sent("sendMessage")) == hermes_delivery.MAX_ATTEMPTS  # попытки были, исход виден
    assert (await worker_for(sessionmaker, telegram).tick()).sent == 0
    assert len(telegram.sent("sendMessage")) == hermes_delivery.MAX_ATTEMPTS  # failed не молотит Telegram


async def test_stale_attempting_rate_limit_does_not_resurrect_global_pause(sessionmaker, owner_sessionmaker):
    """Упавший воркер не должен воскрешать истёкшую глобальную паузу 429.

    Строка в attempting с застарелым `last_error = 'rate_limited'` и истёкшим lease
    возвращается в pending. Если при этом сохранить причину и выставить
    `next_attempt_at = now + lease`, строка сама создаёт новую глобальную паузу:
    свежие тревоги молча не берутся в работу, хотя пауза давно истекла.
    """
    now = datetime.now(UTC)
    stale_id = uuid.uuid4()
    async with transaction(sessionmaker) as s:
        await s.execute(
            text("""
            INSERT INTO swarm_alerts
                (id, kind, key, text, created_at, delivery_state, attempt_no,
                 attempt_started_at, next_attempt_at, expires_at, maybe_duplicate, last_error)
            VALUES (:id, 'k', :k, 'упавший ретрай', :now, 'attempting', 2,
                    :old, :old, :later, true, 'rate_limited')
            """),
            {
                "id": stale_id, "k": str(stale_id), "now": now,
                "old": now - timedelta(seconds=hermes_delivery.ATTEMPT_LEASE_SECONDS + 60),
                "later": now + timedelta(days=1),
            },
        )
    fresh = await make_alert(sessionmaker, at=now)
    async with transaction(sessionmaker) as s:
        claimed = await hermes_delivery.claim(s, at=now)
    assert [item.alert_id for item in claimed] == [fresh]  # истёкшая пауза не блокирует свежую тревогу
    stale = await row_of(owner_sessionmaker, stale_id)
    assert stale[0] == "pending" and stale[2] is True and stale[3] is None
