"""Поиск новых находок на PostgreSQL: приём кандидатов, повторный запуск без дублей, резерв поиска.

Сеть не выходит за пределы процесса: Parallel вызывается через `httpx.MockTransport`, SearXNG —
заглушкой с тем же протоколом. Платных вызовов в тестах нет.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import func, select, text

from swarmdeck.core.crypto import CryptoKeyRing, SecretValue
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import ExternalOperation
from swarmdeck.core.models.findings import FindingRow
from swarmdeck.core.models.usage import UsageEventRow
from swarmdeck.services import budget, credentials, jobs, scheduler
from swarmdeck.services import finding_search as fs
from swarmdeck.services.credentials import ingest_credential
from swarmdeck.testing.factories import digest

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=77)
SOURCE = uuid.UUID(int=78)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    """События находок уходят в заглушку: outbox в этих тестах не проверяется."""
    return recorded_events


class Resolver:
    async def resolve(self, host):
        return ["93.184.216.34"]


class Searx:
    """Поисковик владельца: тот же протокол, что у `SearxngSearch.search`."""

    def __init__(self, items):
        self.items, self.calls = items, []

    async def search(self, query, *, language, limit):
        from swarmdeck.services.tools import SearchItem

        self.calls.append(query)
        return [SearchItem(*item) for item in self.items[:limit]]

    async def aclose(self):
        return None


async def seed_post(sessionmaker, body: str, *, remote_id: str, published: bool = True) -> None:
    async with transaction(sessionmaker) as session:
        await session.execute(
            text(
                "INSERT INTO telegram_registry (id, owner_id, kind, label, remote_id, enabled) "
                "VALUES (:i, :o, 'source', 'Тестовый канал', '@test', true) ON CONFLICT DO NOTHING"
            ),
            {"i": SOURCE, "o": OWNER},
        )
        await session.execute(
            text(
                "INSERT INTO telegram_messages (id, source_id, remote_id, content_hash, body, metrics, published_at) "
                "VALUES (:i, :s, :r, :h, :b, '{}'::jsonb, :p)"
            ),
            {
                "i": uuid.uuid4(), "s": SOURCE, "r": remote_id, "h": digest(remote_id), "b": body,
                "p": None if not published else datetime(2026, 10, 20, 10, 0, tzinfo=UTC),
            },
        )


async def finding_count(sessionmaker) -> int:
    async with transaction(sessionmaker) as session:
        return await session.scalar(select(func.count()).select_from(FindingRow))


# ---- источник 1: посты Telegram -----------------------------------------------------------------------


async def test_posts_become_findings_and_a_second_run_finds_nothing_new(sessionmaker):
    """Первый проход заводит карточку, второй не находит ни постов, ни дублей."""
    await seed_post(sessionmaker, "Free API credits $50 for new accounts https://acme.io/free", remote_id="1")
    await seed_post(sessionmaker, "Погода сегодня хорошая, идём гулять", remote_id="2")

    first = await fs.sweep(sessionmaker, OWNER, parallel=False, searxng=False)
    assert first["scanned"] == 2 and first["candidates"] == 1 and first["created"] == 1
    assert await finding_count(sessionmaker) == 1

    second = await fs.sweep(sessionmaker, OWNER, parallel=False, searxng=False)
    assert second["scanned"] == 0 and second["created"] == 0 and second["duplicates"] == 0
    assert await finding_count(sessionmaker) == 1


async def test_a_post_arriving_later_is_picked_up_while_old_ones_are_not(sessionmaker):
    await seed_post(sessionmaker, "Free credits $20 https://acme.io/free", remote_id="1")
    await fs.sweep(sessionmaker, OWNER, parallel=False, searxng=False)
    await seed_post(sessionmaker, "Free hosting trial $30 https://other.io/trial", remote_id="2")

    stats = await fs.sweep(sessionmaker, OWNER, parallel=False, searxng=False)
    assert stats["scanned"] == 1 and stats["created"] == 1
    assert await finding_count(sessionmaker) == 2


async def test_replaying_every_post_does_not_duplicate_findings(sessionmaker):
    """Отметка потеряна (сброшена вручную) — карточки не размножаются: дедуп делает `ingest_finding`."""
    await seed_post(sessionmaker, "Free credits $20 https://acme.io/free", remote_id="1")
    await fs.sweep(sessionmaker, OWNER, parallel=False, searxng=False)
    async with transaction(sessionmaker) as session:
        await session.execute(
            text("UPDATE source_cursors SET cursor = NULL WHERE source_ref = :r"), {"r": fs.TELEGRAM_CURSOR_REF}
        )
    again = await fs.sweep(sessionmaker, OWNER, parallel=False, searxng=False)
    assert again["scanned"] == 1 and again["created"] == 0 and again["duplicates"] == 1
    assert await finding_count(sessionmaker) == 1


async def test_finding_keeps_unknown_conditions_unknown(sessionmaker):
    """Чего в посте нет, того в карточке нет: карта, гео и срок остаются неизвестными, проверка — неподтверждённой."""
    await seed_post(sessionmaker, "Free credits $15 https://acme.io/free", remote_id="1")
    await fs.sweep(sessionmaker, OWNER, parallel=False, searxng=False)
    async with transaction(sessionmaker) as session:
        card = await session.scalar(select(FindingRow))
        terms = await session.scalar(
            text("SELECT terms FROM offer_revisions WHERE offer_revision_id = :r"),
            {"r": card.offer_revision_id},
        )
    assert card.verification_status == "unconfirmed" and card.verified_at is None
    assert card.is_referral is False and card.credentials_in_post is False
    assert terms["card_requirement"] == "unknown" and terms["geo_allow"] is None and terms["expires_at"] is None
    assert terms["service_id"] == "acme" and terms["amounts"] == [
        {"amount": "15", "unit": "usd", "unit_label": None, "period": "unknown", "scope": "unknown", "conditions": None}
    ]


async def test_service_id_variants_of_one_post_set_do_not_multiply_cards(sessionmaker):
    """`oumi`, `oumi-ai`, `oumi-platform` в разных постах — одна карточка, а не три."""
    for index, host in enumerate(("oumi.io", "oumi-ai.io", "oumi-platform.io"), start=1):
        await seed_post(sessionmaker, f"Free API credits $40 https://{host}/free", remote_id=str(index))
    stats = await fs.sweep(sessionmaker, OWNER, parallel=False, searxng=False)
    assert stats["candidates"] == 1 and stats["created"] == 1
    assert await finding_count(sessionmaker) == 1


async def test_a_very_old_post_moves_the_mark_but_does_not_become_a_finding(sessionmaker):
    """Хвост из прошлого века: отметка двигается (иначе он читался бы вечно), карточки нет.

    Срок хранения находок — 30 дней, так что акция из старого поста к моменту находки уже истекла.
    """
    await seed_post(sessionmaker, "Free credits $20 https://acme.io/free", remote_id="1", published=False)
    async with transaction(sessionmaker) as session:
        await session.execute(text("UPDATE telegram_messages SET observed_at = now() - interval '90 days'"))
    stats = await fs.sweep(sessionmaker, OWNER, parallel=False, searxng=False)
    assert stats["scanned"] == 1 and stats["candidates"] == 0 and stats["created"] == 0
    async with transaction(sessionmaker) as session:
        assert await session.scalar(select(FindingRow)) is None
        cursor = await session.scalar(
            text("SELECT cursor FROM source_cursors WHERE source_ref = :r"), {"r": fs.TELEGRAM_CURSOR_REF}
        )
    assert cursor is not None  # хвост отмечен обработанным


async def test_the_mark_never_moves_backwards(sessionmaker):
    """Два прохода сразу не должны откатить отметку к началу и перечитать принятые посты."""
    await seed_post(sessionmaker, "Free credits $20 https://acme.io/free", remote_id="1")
    await fs.sweep(sessionmaker, OWNER, parallel=False, searxng=False)
    async with transaction(sessionmaker) as session:
        before = await session.scalar(
            text("SELECT cursor FROM source_cursors WHERE source_ref = :r"), {"r": fs.TELEGRAM_CURSOR_REF}
        )
        await fs._advance_watermark(session, "2000-01-01T00:00:00+00:00|00000000-0000-0000-0000-000000000000")
    async with transaction(sessionmaker) as session:
        after = await session.scalar(
            text("SELECT cursor FROM source_cursors WHERE source_ref = :r"), {"r": fs.TELEGRAM_CURSOR_REF}
        )
    assert after == before


# ---- источник 2 и 3: Parallel и резерв ----------------------------------------------------------------


async def test_parallel_unavailable_falls_back_to_the_search_engine(sessionmaker):
    """Parallel не настроен — проход не падает и не молчит: работает резервный поисковик."""
    searx = Searx([("Acme free tier", "https://acme.io/free", "Free API credits $100 for new accounts")])
    stats = await fs.sweep(sessionmaker, OWNER, searxng=searx)

    # Резерв идёт по общим запросам и по .ai-доменам: оба набора уходят в поисковик.
    expected = list(fs.PARALLEL_QUERIES) + list(fs.AI_QUERIES)
    assert stats["sources"] == ["searxng"] and stats["searxng"] == len(expected) and stats["created"] == 1
    assert searx.calls == expected
    assert await finding_count(sessionmaker) == 1


async def test_a_working_parallel_does_not_spend_the_fallback(sessionmaker):
    class Working:
        def __init__(self):
            self.calls = []

        async def search(self, query, *, limit, run_key):
            self.calls.append((query, run_key))
            return [fs.candidate_from_result("Acme free tier", "https://acme.io/free", "Free API credits $100", source="parallel")]

    parallel, searx = Working(), Searx([("Other", "https://other.io/free", "Free credits $5")])
    stats = await fs.sweep(sessionmaker, OWNER, parallel=parallel, searxng=searx)

    assert stats["sources"] == ["parallel"] and stats["parallel"] == len(fs.PARALLEL_QUERIES)
    assert searx.calls == []  # резерв не тратится, когда основной источник ответил
    assert await finding_count(sessionmaker) == 1


async def test_the_same_offer_from_a_post_and_from_search_is_one_card(sessionmaker):
    """Пост и результат поиска про один сервис — одна карточка (иначе две ревизии с разными суммами)."""
    await seed_post(sessionmaker, "Free credits $20 https://acme.io/free", remote_id="1")
    searx = Searx([("Acme", "https://acme.io/free", "Free API credits $20 for new accounts")])
    stats = await fs.sweep(sessionmaker, OWNER, parallel=False, searxng=searx)
    assert stats["candidates"] == 1 and stats["created"] == 1
    assert await finding_count(sessionmaker) == 1


# ---- платный вызов Parallel ---------------------------------------------------------------------------


async def enable_parallel(sessionmaker, *, price="0.001", transport=None):
    """Ключ, включённый инструмент и настроенный бюджет расходников — как в бою, но без сети."""
    master, hmac_key = os.urandom(32), os.urandom(32)
    keys = CryptoKeyRing({1: master}, 1)
    async with transaction(sessionmaker) as session:
        credential = await ingest_credential(
            session, provider="parallel", kind="api_key", label="parallel-search",
            secret=SecretValue("synthetic-" + os.urandom(16).hex()),
            master_keys=keys, hmac_key=hmac_key, actor_id=str(OWNER), owner_authorized=True,
        )
        # Владелец включил ключ вручную: без `manual_enabled` секрет не читается (как в реестре инструментов).
        await credentials.set_manual_enabled(
            session, credential.credential_id, True, expected_revision=credential.revision, actor_id=str(OWNER),
            owner_authorized=True,
        )
        await session.execute(
            text(
                "INSERT INTO tool_defs (tool_id, name, kind, adapter, base_url, host, auth_scheme, credential_id, "
                "price_per_call_usd, enabled) VALUES (:i, 'parallel-search', 'search', 'parallel_search', "
                "'https://api.parallel.ai', 'api.parallel.ai', 'x_api_key', :c, :p, true)"
            ),
            {"i": uuid.uuid4(), "c": uuid.UUID(credential.credential_id), "p": price},
        )
        policy = await budget.get_budget_policy(session, "consumables")
        await budget.edit_budget_policy(
            session, "consumables", limit_usd="1", window_seconds=86400, enabled=True, configured=True,
            expected_revision=int(policy.revision),
        )
    return keys


def parallel_transport(results=None):
    sent = []

    def handler(request):
        sent.append(request)
        payload = {"results": results if results is not None else [
            {"url": "https://acme.io/free", "title": "Acme free tier", "excerpts": ["Free API credits $100"]}
        ]}
        return httpx.Response(200, json=payload)

    return httpx.MockTransport(handler), sent


async def test_parallel_call_is_admitted_sent_once_and_settled(sessionmaker):
    """Платный вызов идёт через допуск и резерв: операция `tool_call`, стоимость — по тарифу реестра."""
    keys = await enable_parallel(sessionmaker)
    transport, sent = parallel_transport()
    stats = await fs.sweep(
        sessionmaker, OWNER,
        parallel=fs.ParallelSource(sessionmaker, keys=keys, resolver=Resolver(), transport=transport),
        searxng=False,
    )
    assert stats["parallel"] == len(fs.PARALLEL_QUERIES) and stats["created"] == 1
    assert len(sent) == len(fs.PARALLEL_QUERIES)  # один запрос — один вызов
    assert all(request.headers.get("x-api-key", "").startswith("synthetic-") for request in sent)
    async with transaction(sessionmaker) as session:
        operations = (await session.scalars(select(ExternalOperation))).all()
        usage = (await session.scalars(select(UsageEventRow))).all()
    assert len(operations) == len(fs.PARALLEL_QUERIES)
    assert {operation.kind for operation in operations} == {"tool_call"}
    assert {operation.state for operation in operations} == {"succeeded"}
    assert {operation.workflow_scope for operation in operations} == {fs.WORKFLOW_SCOPE}
    paid = [event for event in usage if event.cost_usd is not None]
    assert paid and all(str(event.cost_usd).startswith("0.001") for event in paid)


async def test_a_rejected_provider_marks_the_call_failed_and_uses_the_fallback(sessionmaker):
    """Отказ провайдера после отправки: операция failed, стоимость неизвестна, проход идёт резервом."""
    keys = await enable_parallel(sessionmaker)
    transport = httpx.MockTransport(lambda request: httpx.Response(401, json={"error": "bad key"}))
    searx = Searx([("Acme", "https://acme.io/free", "Free API credits $100")])
    stats = await fs.sweep(
        sessionmaker, OWNER,
        parallel=fs.ParallelSource(sessionmaker, keys=keys, resolver=Resolver(), transport=transport),
        searxng=searx,
    )
    assert stats["sources"] == ["searxng"] and stats["created"] == 1
    async with transaction(sessionmaker) as session:
        states = set((await session.scalars(select(ExternalOperation.state))).all())
        costs = [event.cost_usd for event in (await session.scalars(select(UsageEventRow))).all()]
    assert states == {"failed"} and costs and all(cost is None for cost in costs)


async def test_without_a_master_key_parallel_is_skipped_and_the_fallback_answers(sessionmaker):
    """Ключ шифрования недоступен — секрет не читается: источник честно недоступен, а не «пусто»."""
    await enable_parallel(sessionmaker)
    searx = Searx([("Acme", "https://acme.io/free", "Free API credits $100")])
    stats = await fs.sweep(
        sessionmaker, OWNER,
        parallel=fs.ParallelSource(sessionmaker, keys=None, resolver=Resolver()),
        searxng=searx,
    )
    assert stats["sources"] == ["searxng"] and stats["created"] == 1


async def test_a_setup_failure_releases_the_reservation(sessionmaker):
    """Допуск выдан, но до отправки не дошло (DNS отказ): резерв снимается, а не висит до сверки."""

    class NoDns:
        async def resolve(self, host):
            raise OSError("dns down")

    keys = await enable_parallel(sessionmaker)
    transport, sent = parallel_transport()
    stats = await fs.sweep(
        sessionmaker, OWNER,
        parallel=fs.ParallelSource(sessionmaker, keys=keys, resolver=NoDns(), transport=transport),
        searxng=False,
    )
    assert stats["sources"] == [] and sent == []  # ни одного сетевого вызова
    async with transaction(sessionmaker) as session:
        states = set((await session.scalars(select(ExternalOperation.state))).all())
        reservations = set(
            (await session.scalars(text("SELECT state FROM budget_reservations"))).all()
        )
    assert states == {"failed"} and reservations == {"released"}


async def test_the_same_slot_does_not_pay_twice(sessionmaker):
    """Повтор прохода в том же слоте не оплачивает тот же запрос второй раз (B30)."""
    keys = await enable_parallel(sessionmaker)
    transport, sent = parallel_transport()
    source = fs.ParallelSource(sessionmaker, keys=keys, resolver=Resolver(), transport=transport)
    moment = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)
    await fs.sweep(sessionmaker, OWNER, now=moment, parallel=source, searxng=False)
    await fs.sweep(sessionmaker, OWNER, now=moment, parallel=source, searxng=False)
    assert len(sent) == len(fs.PARALLEL_QUERIES)  # второй проход не отправил ни одного нового запроса


# ---- регистрация джобы ---------------------------------------------------------------------------------


async def test_the_job_is_registered_and_enabled_on_its_six_hour_schedule(sessionmaker):
    """Джоба создаётся включённой: смысл правки в том, что поиск до сих пор не запускался вообще."""
    registry = jobs.build_registry(sessionmaker, OWNER, swarm=True)
    assert "findings_search" in registry and registry["findings_search"].needs_network is True
    assert jobs.DEFAULT_SCHEDULES["findings_search"]["expression"] == "0 */6 * * *"
    async with transaction(sessionmaker) as session:
        await jobs.ensure_default_jobs(session, registry)
        job = await scheduler.find_job(session, "findings_search")
    assert job is not None and job.schedule["expression"] == "0 */6 * * *" and job.enabled is True


async def test_the_job_handler_returns_a_readable_summary(sessionmaker):
    await seed_post(sessionmaker, "Free credits $20 https://acme.io/free", remote_id="1")
    registry = jobs.build_registry(sessionmaker, OWNER, swarm=True)
    async with transaction(sessionmaker) as session:
        await jobs.ensure_default_jobs(session, registry)
        job = await scheduler.find_job(session, "findings_search")
    summary = await registry["findings_search"].handler(job, datetime.now(UTC))
    assert "кандидатов: 1" in summary and "создано: 1" in summary


async def test_the_job_is_absent_without_an_owner(sessionmaker):
    """У фонового поиска нет владельца — нет и находок: джоба не регистрируется."""
    assert "findings_search" not in jobs.build_registry(sessionmaker)
