"""budget-guard: подсчёт расхода из журнала учёта, сверка квот, автостоп, еженедельная ведомость.

Чистые проверки (квоты, предложения, рендер ведомости) — без БД; подсчёт, стоп-флаг и дедуп алертов —
на PostgreSQL (маркер `pg`).
"""

import dataclasses
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task
from swarmdeck.services import budget_guard, system, tasks
from swarmdeck.services.budget_guard import (
    Breakdown,
    GuardInputs,
    QuotaBreach,
    ScopeInput,
    UsageTotals,
    WeeklyData,
    evaluate_quotas,
    propose,
    render_weekly,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError

OWNER = uuid.UUID(int=85)
NOW = datetime(2026, 10, 15, 12, 30, tzinfo=UTC)


def scope(scope="paid_global", *, enabled=True, configured=True, limit="50", known="0", unsettled="0", held="0"):
    return ScopeInput(
        scope=scope, enabled=enabled, configured=configured,
        limit_usd=None if limit is None else Decimal(limit),
        window_seconds=86400,
        known_usd=Decimal(known), unsettled_usd=Decimal(unsettled), held_usd=Decimal(held),
    )


def inputs(*scopes, daily_known="0", daily_limit="200"):
    return GuardInputs(
        scopes=tuple(scopes), daily_paid_known_usd=Decimal(daily_known), daily_limit_usd=Decimal(daily_limit)
    )


# ---- сверка квот (чистая) ---------------------------------------------------------------------------------------


def test_under_all_limits_no_breach():
    assert evaluate_quotas(inputs(scope(), scope("consumables", limit=None, configured=False))) == []


def test_policy_breach_when_total_exceeds_limit_and_exact_limit_is_not_a_breach():
    over = evaluate_quotas(inputs(scope(known="40", unsettled="8", held="3")))  # 51 > 50
    assert [b.scope for b in over] == ["paid_global"] and over[0].source == "policy"
    assert over[0].over_by_usd == Decimal(1) and over[0].limit_usd == Decimal(50)
    assert evaluate_quotas(inputs(scope(known="50"))) == []  # ровно лимит — ещё не превышение


def test_consumables_scope_is_checked_too():
    over = evaluate_quotas(inputs(scope(), scope("consumables", limit="5", known="6")))
    assert [b.scope for b in over] == ["consumables"]


def test_daily_default_ceiling_applies_only_without_an_active_paid_policy():
    # политика выключена или не настроена → потолок $200/сутки (решение владельца 2026-10-16)
    for disabled in (scope(enabled=False), scope(configured=False, limit=None)):
        over = evaluate_quotas(inputs(disabled, daily_known="250"))
        assert [(b.scope, b.source) for b in over] == [("daily_paid", "daily_default")]
        assert over[0].limit_usd == Decimal(200) and over[0].over_by_usd == Decimal(50)
    # настроенная политика владельца заменяет встроенный потолок, даже если он выше
    assert evaluate_quotas(inputs(scope(limit="500"), daily_known="250")) == []
    # и потолок не бьёт по не-платному: default смотрит только settled платный расход
    assert evaluate_quotas(inputs(scope(enabled=False), daily_known="200")) == []


def test_breach_texts_name_the_quota():
    policy = QuotaBreach("paid_global", "policy", Decimal(50), Decimal("61.5"), Decimal("11.5"))
    daily = QuotaBreach("daily_paid", "daily_default", Decimal(200), Decimal(250), Decimal(50))
    assert "квоте 50 USD" in budget_guard._breach_text(policy, autostop=True) and "СТОП" in budget_guard._breach_text(policy, autostop=True)
    assert "2026-10-16" in budget_guard._breach_text(daily, autostop=True)


def test_cost_enforcement_off_disables_numeric_limits():
    values = inputs(scope(known="1000"), daily_known="1000")
    values = dataclasses.replace(values, cost_limits_enabled=False)
    assert evaluate_quotas(values) == []


# ---- ведомость: предложения и рендер (чистые) ---------------------------------------------------------------------


def _weekly(**kw):
    usage = UsageTotals(
        since=NOW - timedelta(days=7), until=NOW, tokens_in=kw.pop("tokens_in", 1000), tokens_out=kw.pop("tokens_out", 100),
        calls=kw.pop("calls", 3), cost_usd=Decimal(kw.pop("cost", "1.5")),
        by_model=tuple(kw.pop("by_model", ())), by_role=tuple(kw.pop("by_role", ())), by_swarm=tuple(kw.pop("by_swarm", ())),
    )
    data = WeeklyData(
        week="2026-W42", since=usage.since, until=usage.until,
        paid_known_usd=Decimal(kw.pop("paid", "1")), consumables_known_usd=Decimal(kw.pop("consumables", "0.5")),
        usage=usage, findings_new=kw.pop("findings_new", 4), findings_verified=kw.pop("findings_verified", 2),
        keys_harvested=kw.pop("keys", 1), claims_succeeded=kw.pop("claims", 1), stops=kw.pop("stops", 0),
        proposals=(),
    )
    return dataclasses.replace(data, proposals=propose(data))


def test_proposals_fire_on_their_triggers_only():
    assert "подтверждённой добычи нет" in propose(_weekly(paid="3", findings_verified=0, keys=0, claims=0))[0]
    assert "без платного расхода" in propose(_weekly(paid="0", consumables="0"))[0]
    assert "расходники claim дороже" in propose(_weekly(paid="1", consumables="2"))[0]
    loud = Breakdown("m1", 8000, 100, 9, Decimal(9))
    quiet = Breakdown("m2", 1100, 10, 1, Decimal(0))
    text = propose(_weekly(by_model=(loud, quiet), tokens_in=9100, tokens_out=110))[0]
    assert "m1" in text and "88%" in text  # 8100 из 9210
    assert any("автостопов" in p for p in propose(_weekly(stops=2)))
    # ровная неделя: ни одного триггера
    assert propose(_weekly(by_model=(Breakdown("m1", 500, 50, 2, Decimal(1)), Breakdown("m2", 500, 50, 2, Decimal(1))))) == ()


def test_render_has_the_five_sections_of_the_unified_format():
    data = _weekly(by_model=(Breakdown("kimi-k3", 800, 80, 2, Decimal("1.25")),), stops=1)
    text = render_weekly(data)
    assert "ВЕДОМОСТЬ БЮДЖЕТА — 2026-W42" in text
    for section in ("ПЕРИОД:", "ЧТО ПРОВЕРЕНО:", "НАХОДКИ:", "ДЕЙСТВИЯ:", "ПРЕДЛОЖЕНИЯ ВЛАДЕЛЬЦУ:"):
        assert section in text
    assert "$1" in text and "$0.5" in text and "kimi-k3: 880 ток. (2 выз., $1.25)" in text
    assert "автостопов по бюджету за период: 1" in text
    barren = render_weekly(_weekly(paid="1", findings_new=0, findings_verified=0, keys=0, claims=0))
    assert "— замечаний нет" not in barren  # расход без добычи → предложение есть
    assert "замечаний нет" in render_weekly(_weekly())  # ровная неделя: триггеров нет


# ---- PostgreSQL: подсчёт, стоп-флаг, ведомость ---------------------------------------------------------------------

pg = pytest.mark.pg


async def _seed_usage(s, rows):
    """(attempt_id, task_id, model, in, out, cost, occurred_at); вставка в обход FK — только в тесте."""
    await s.execute(text("SET session_replication_role = replica"))
    for att, tid, model, tin, tout, cost, at in rows:
        ev = uuid.uuid4()
        await s.execute(text(
            "INSERT INTO usage_events (event_id, event_key, entry_kind, accounting_revision, attempt_id, task_id, service, purpose, kind, sent,"
            " tokens_in, tokens_out, cost_basis, occurred_at, model) VALUES (:ev, :k, 'attempt_final', 1, :att, :t, 'svc', 'task', 'llm_request', 'yes',"
            " :ti, :to, 'free_confirmed', :at, :m)"), {"ev": ev, "k": str(ev), "att": att, "t": tid, "ti": tin, "to": tout, "at": at, "m": model})
        await s.execute(text(
            "INSERT INTO usage_settlements (attempt_id, initial_event_id, latest_event_id, accounting_revision, service, purpose, kind,"
            " initial_sent, tokens_in, tokens_out, cost_basis, occurred_at, observed_at, model, paid, effective_cost_usd, effective_cost_at)"
            " VALUES (:att, :ev, :ev, 1, 'svc', 'task', 'llm_request', 'yes', :ti, :to,"
            " 'free_confirmed', :at, :at, :m, true, :cost, :at)"),
            {"att": att, "ev": ev, "ti": tin, "to": tout, "at": at, "m": model, "cost": cost})
    await s.execute(text("SET session_replication_role = DEFAULT"))


async def _seed_settled(s, rows):
    """(attempt_id, scope, cost, effective_at): settled-резерв + settlement — выборка денег по области."""
    await s.execute(text("SET session_replication_role = replica"))
    for att, scope_name, cost, at in rows:
        ev = uuid.uuid4()
        await s.execute(text(
            "INSERT INTO usage_events (event_id, event_key, entry_kind, accounting_revision, attempt_id, task_id, service, purpose, kind, sent,"
            " cost_basis, occurred_at) VALUES (:ev, :k, 'attempt_final', 1, :att, NULL, 'svc', 'task', 'llm_request', 'yes', 'provider_reported', :at)"),
            {"ev": ev, "k": str(ev), "att": att, "at": at})
        await s.execute(text(
            "INSERT INTO usage_settlements (attempt_id, initial_event_id, latest_event_id, accounting_revision, service, purpose, kind,"
            " initial_sent, cost_basis, occurred_at, observed_at, paid, effective_cost_usd, effective_cost_at)"
            " VALUES (:att, :ev, :ev, 1, 'svc', 'task', 'llm_request', 'yes', 'provider_reported', :at, :at, true, :cost, :at)"),
            {"att": att, "ev": ev, "at": at, "cost": cost})
        await s.execute(text(
            "INSERT INTO budget_reservations (reservation_id, attempt_id, upper_bound_usd, source_revision, price_revision, state,"
            " actual_cost_usd, dispatched_at, settled_at) VALUES (:r, :att, :cost, 1, 1, 'settled', :cost, :at, :at)"),
            {"r": uuid.uuid5(uuid.NAMESPACE_URL, f"bg:{att}"), "att": att, "cost": cost, "at": at})
        await s.execute(text("INSERT INTO reservation_scopes (reservation_id, scope, policy_revision)"
                             " VALUES (:r, :scope, 1)"),
                        {"r": uuid.uuid5(uuid.NAMESPACE_URL, f"bg:{att}"), "scope": scope_name})
    await s.execute(text("SET session_replication_role = DEFAULT"))


@pg
async def test_collect_usage_sums_tokens_and_money_by_model_role_and_swarm(sessionmaker, owner_sessionmaker):
    async with transaction(sessionmaker) as s:
        a = uuid.UUID((await tasks.create_task(s, goal="искать ключи", created_by=OWNER, role="finder")).task_id)
    b = uuid.uuid4()
    async with transaction(owner_sessionmaker) as s:
        await s.execute(text(
            "INSERT INTO tasks (id, parent_id, root_id, depth, role, source, goal, params, important, priority, state, revision, created_by,"
            " input_artifact_ids, artifact_ids) VALUES (:b, :a, :a, 1, 'browser', 'spawn', 'открыть страницу', '{}', false, 3, 'queued', 1, :o, '{}', '{}')"),
            {"b": b, "a": a, "o": OWNER})
        await _seed_usage(s, [
            (uuid.uuid4(), a, "m1", 1000, 100, "0.10", NOW - timedelta(hours=1)),
            (uuid.uuid4(), a, "m1", 500, 50, "0.05", NOW - timedelta(hours=2)),
            (uuid.uuid4(), b, "m2", 200, 20, "0.02", NOW - timedelta(hours=3)),
            (uuid.uuid4(), a, "m1", 9999, 999, "9.99", NOW - timedelta(days=8)),  # вне окна 24 ч
        ])
        # вторая ревизия учёта той же попытки не должна удваивать settlement в разбивке по ролям/роям
        first = (await s.execute(text("SELECT attempt_id, event_id FROM usage_events WHERE task_id = :a LIMIT 1"), {"a": a})).one()
        await s.execute(text("SET session_replication_role = replica"))
        await s.execute(text(
            "INSERT INTO usage_events (event_id, event_key, entry_kind, accounting_revision, correction_of, attempt_id, task_id, service, purpose,"
            " kind, sent, cost_basis, occurred_at) VALUES (:ev, :k, 'adjustment', 2, :corr, :att, :t, 'svc', 'task', 'llm_request', 'yes',"
            " 'provider_reported', :at)"),
            {"ev": uuid.uuid4(), "k": str(uuid.uuid4()), "corr": first[1], "att": first[0], "t": a, "at": NOW - timedelta(hours=1)})
        await s.execute(text("SET session_replication_role = DEFAULT"))
    async with transaction(sessionmaker) as s:
        rep = await budget_guard.collect_usage(s, since=NOW - timedelta(hours=24), until=NOW)
    assert rep.tokens_in == 1700 and rep.tokens_out == 170 and rep.calls == 3 and rep.cost_usd == Decimal("0.17")
    assert {m.label: m.tokens_total for m in rep.by_model} == {"m1": 1650, "m2": 220}
    roles = {r.label: r for r in rep.by_role}
    assert roles["finder"].tokens_total == 1650 and roles["browser"].tokens_total == 220
    assert len(rep.by_swarm) == 1 and rep.by_swarm[0].tokens_total == 1870 and rep.by_swarm[0].calls == 3
    assert str(a)[:8] in rep.by_swarm[0].label and "искать ключи" in rep.by_swarm[0].label
    async with transaction(sessionmaker) as s:  # окно на неделю забирает и восьмидневный вызов
        week = await budget_guard.collect_usage(s, since=NOW - timedelta(days=7) - timedelta(days=2), until=NOW)
    assert week.tokens_in == 11699 and week.calls == 4


@pg
async def test_known_cost_in_scope_counts_only_settled_paid_inside_the_window(sessionmaker, owner_sessionmaker):
    async with transaction(owner_sessionmaker) as s:
        await _seed_settled(s, [
            (uuid.uuid4(), "paid_global", "10", NOW - timedelta(hours=2)),
            (uuid.uuid4(), "paid_global", "5", NOW - timedelta(hours=1)),
            (uuid.uuid4(), "consumables", "1.5", NOW - timedelta(hours=1)),
            (uuid.uuid4(), "paid_global", "7", NOW - timedelta(days=2)),  # вне окна
        ])
    async with transaction(sessionmaker) as s:
        day = await budget_guard.known_cost_in_scope(s, "paid_global", since=NOW - timedelta(hours=24), until=NOW)
        consumables = await budget_guard.known_cost_in_scope(s, "consumables", since=NOW - timedelta(hours=24), until=NOW)
        week = await budget_guard.known_cost_in_scope(s, "paid_global", since=NOW - timedelta(days=7), until=NOW)
    assert day == Decimal(15) and consumables == Decimal("1.5") and week == Decimal(22)


async def _clear_stop_state(sessionmaker, owner_sessionmaker) -> None:
    """Снять СТОП-барьер и паузу системы: тест ставит их намеренно, но они не должны течь
    в другие тесты полного прогона (иначе worker не берёт задачи — test_composition)."""
    async with transaction(owner_sessionmaker) as s:
        await s.execute(text("DELETE FROM stop_acks"))  # снять ссылки, затем сами барьеры
        await s.execute(text("DELETE FROM stop_barriers"))
    async with transaction(sessionmaker) as s:
        await s.execute(text("UPDATE system_control SET paused = false, pause_reason = NULL"))


@pg
async def test_guard_stops_the_swarm_on_breach_and_is_idempotent(sessionmaker, owner_sessionmaker):
    async with transaction(sessionmaker) as s:
        tid = uuid.UUID((await tasks.create_task(s, goal="тратить", created_by=OWNER, role="finder")).task_id)
    async with transaction(owner_sessionmaker) as s:  # $60 settled при лимите политики $50 (сид миграции 0002)
        await _seed_settled(s, [(uuid.uuid4(), "paid_global", "60", NOW - timedelta(hours=1))])
    async with transaction(sessionmaker) as s:
        outcome = await budget_guard.run_guard(s, now=NOW, autostop=True)
    assert [b.scope for b in outcome.breaches] == ["paid_global"] and outcome.stop_created and outcome.stop_active
    assert outcome.alerts_created == 1
    async with transaction(sessionmaker) as s:
        control = await system.get_system_control(s)
        assert control.paused and "Автостоп: расход" in (control.pause_reason or "")
        barrier = (await s.execute(text("SELECT reason, state FROM stop_barriers"))).one()
        assert barrier.reason == "autostop_cost"
        task = await s.get(Task, tid)
        assert task.state == "paused"  # стоп-флаг остановил роевую задачу
        alert = (await s.execute(text(
            "SELECT source, priority, incident, dedupe_key, text FROM postman_messages"))).one()
        assert alert.priority == "alert" and alert.incident is True
        assert alert.dedupe_key == f"budget_stop:paid_global:{NOW.date().isoformat()}"
        assert "60 USD" in alert.text and "квоте 50 USD" in alert.text
        with pytest.raises(SwarmError) as err:  # новая работа при СТОПе не принимается
            await tasks.create_task(s, goal="ещё тратить", created_by=OWNER, role="finder")
        assert err.value.code is ErrorCode.system_paused
    async with transaction(sessionmaker) as s:  # повторный прогон: ни второго барьера, ни второго алерта
        again = await budget_guard.run_guard(s, now=NOW + timedelta(minutes=15), autostop=True)
        assert again.stop_active and not again.stop_created and again.alerts_created == 0
    await _clear_stop_state(sessionmaker, owner_sessionmaker)


@pg
async def test_guard_leaves_a_calm_system_running(sessionmaker):
    async with transaction(sessionmaker) as s:
        outcome = await budget_guard.run_guard(s, now=NOW, autostop=True)
    assert outcome.breaches == () and not outcome.stop_active and outcome.alerts_created == 0
    async with transaction(sessionmaker) as s:
        assert not (await system.get_system_control(s)).paused


@pg
async def test_daily_default_ceiling_stops_when_policy_disabled(sessionmaker, owner_sessionmaker):
    async with transaction(owner_sessionmaker) as s:  # владелец выключил политику; потолок $200 (2026-10-16) остаётся
        await s.execute(text("UPDATE budget_policies SET enabled = false WHERE scope = 'paid_global'"))
        await _seed_settled(s, [(uuid.uuid4(), "paid_global", "250", NOW - timedelta(hours=1))])
    async with transaction(sessionmaker) as s:
        outcome = await budget_guard.run_guard(s, now=NOW, autostop=True)
    assert [(b.scope, b.source) for b in outcome.breaches] == [("daily_paid", "daily_default")]
    assert outcome.stop_created and outcome.alerts_created == 1


@pg
async def test_weekly_statement_counts_value_and_is_issued_once_a_week(sessionmaker, owner_sessionmaker):
    async with transaction(sessionmaker) as s:
        await tasks.create_task(s, goal="недельная задача", created_by=OWNER, role="researcher")
    async with transaction(owner_sessionmaker) as s:
        await _seed_settled(s, [
            (uuid.uuid4(), "paid_global", "12.5", NOW - timedelta(days=1)),
            (uuid.uuid4(), "consumables", "2", NOW - timedelta(days=2)),
        ])
        await s.execute(text("SET session_replication_role = replica"))
        f1, f2 = uuid.uuid4(), uuid.uuid4()
        await s.execute(text(
            "INSERT INTO findings (finding_id, owner_id, offer_identity_id, offer_revision_id, status, verification_status, verified_at, created_at)"
            " VALUES (:f, :o, :i, :r, 'new', 'confirmed_terms', :at, :at)"),
            {"f": f1, "o": OWNER, "i": uuid.uuid4(), "r": uuid.uuid4(), "at": NOW - timedelta(days=1)})
        await s.execute(text(
            "INSERT INTO findings (finding_id, owner_id, offer_identity_id, offer_revision_id, status, created_at)"
            " VALUES (:f, :o, :i, :r, 'new', :at)"), {"f": f2, "o": OWNER, "i": uuid.uuid4(), "r": uuid.uuid4(), "at": NOW - timedelta(hours=2)})
        await s.execute(text(
            "INSERT INTO credentials (credential_id, provider, zone, kind, label, mask, created_at)"
            " VALUES (:c, 'openai', 'harvested', 'api_key', 'добытый', 'abcd', :at)"), {"c": uuid.uuid4(), "at": NOW - timedelta(days=3)})
        await s.execute(text(
            "INSERT INTO credentials (credential_id, provider, zone, kind, label, mask, created_at)"
            " VALUES (:c, 'openai', 'owner', 'api_key', 'свой', 'wxyz', :at)"), {"c": uuid.uuid4(), "at": NOW - timedelta(days=1)})
        await s.execute(text(
            "INSERT INTO claim_attempts (claim_id, owner_id, finding_id, state, route, updated_at)"
            " VALUES (:c, :o, :f, 'succeeded', 'auto', :at)"), {"c": uuid.uuid4(), "o": OWNER, "f": f1, "at": NOW - timedelta(hours=5)})
        await s.execute(text(
            "INSERT INTO claim_attempts (claim_id, owner_id, finding_id, state, route, updated_at)"
            " VALUES (:c, :o, :f, 'failed', 'auto', :at)"), {"c": uuid.uuid4(), "o": OWNER, "f": f2, "at": NOW - timedelta(hours=4)})
        await s.execute(text(
            "INSERT INTO stop_barriers (barrier_id, stop_epoch, restore_epoch, reason, state, requested_at, "
            "deadline_at, required_participants, system_hold_id) "
            "VALUES (:i, 1, 0, 'autostop_cost', 'requested', :at, :at, '{}', :h)"),
            {"i": uuid.uuid4(), "at": NOW - timedelta(days=1), "h": uuid.uuid4()})
        await s.execute(text("SET session_replication_role = DEFAULT"))
    async with transaction(sessionmaker) as s:
        first = await budget_guard.weekly_statement(s, now=NOW)
    assert first["created"] and first["week"] == "2026-W42"
    text_value = first["text"]
    for section in ("ПЕРИОД:", "ЧТО ПРОВЕРЕНО:", "НАХОДКИ:", "ДЕЙСТВИЯ:", "ПРЕДЛОЖЕНИЯ ВЛАДЕЛЬЦУ:"):
        assert section in text_value
    assert "$12.5" in text_value and "$2" in text_value  # платное и расходники раздельно
    assert "находок 2 (подтверждено 1), ключей 1, успешных claim 1" in text_value
    assert "автостопов по бюджету за период: 1" in text_value
    async with transaction(sessionmaker) as s:  # та же ISO-неделя — повторной ведомости нет
        assert (await budget_guard.weekly_statement(s, now=NOW + timedelta(days=2)))["created"] is False
        assert (await s.execute(text(
            "SELECT count(*) FROM postman_messages WHERE priority = 'digest'"))).scalar() == 1


@pg
async def test_guard_status_reports_limits_and_breach_without_stopping(sessionmaker, owner_sessionmaker):
    async with transaction(owner_sessionmaker) as s:
        await _seed_settled(s, [(uuid.uuid4(), "paid_global", "75", NOW - timedelta(hours=1))])
    async with transaction(sessionmaker) as s:
        status = await budget_guard.guard_status(s, now=NOW)
    scopes = {row["scope"]: row for row in status["scopes"]}
    assert scopes["paid_global"]["limit_usd"] == "50" and scopes["paid_global"]["total_usd"] == "75"
    assert status["breaches"][0]["scope"] == "paid_global" and status["daily_limit_usd"] == "200"
    assert status["paused"] is False  # статус — только взгляд; стоп делает run_guard
    async with transaction(sessionmaker) as s:
        assert not (await system.get_system_control(s)).paused
