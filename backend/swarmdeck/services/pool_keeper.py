"""POOL-KEEPER: хозяин расходников claim — расход по журналу claim, прогноз «кончатся через N дней»
с датой, под-инвентарь аккаунтов (сервис / почта / статус верификации), алерт при <7 днях запаса.

Роль pool-keeper (Тир 4, `архитектура/РОЛИ-2026-10-17.md`; сид — `agents/prompts/role__pool-keeper.md`)
формулирует ведомость и предложения; сервис — механика без LLM и без LLM-вызовов (ПД-1):

- Запас и расход считаются из СУЩЕСТВУЮЩИХ таблиц конвейера (`services/claim_pipeline.py`),
  новых таблиц и миграций не требуется:
  - запас расходников — `claim_consumables` (status='ready', остаток = max_uses − uses);
  - расход (темп) — журнал claim `claim_attempts`: одна попытка резервирует ровно один расходник
    (`_allocate_consumable` делает `uses += 1` при постановке), значит счёт попыток вида за окно —
    это и есть расход вида за окно;
  - прокси — `proxy_pool`: живой = enabled и health != 'dead'.
- Прогноз: `days_left = запас / темп` и дата `now + days_left` — заранее, а не «уже кончаются».
  Темпа нет (расход 0 за окно) — честное «запас не тает», выдуманной даты нет.
- Смертность прокси журналом claim НЕ покрыта (переходы health нигде не пишутся): для прокси
  строится учёт запаса и спроса, а не прогноз даты — честное «нет данных» с предложением
  журналировать переходы (см. ведомость). Пустой живой пул при ненулевом спросе — всё равно алерт.
- Алерт (< ALERT_THRESHOLD_DAYS запаса) — только через почтальона (`services/postman.enqueue`,
  ПД-1): приоритет alert, `incident=False` (полки — не красный прод: тихие часы действуют, ПД-2),
  дедуп по виду раз в сутки (`dedupe_key="pool-keeper:low:<kind>"`), чтобы не спамить владельца.
- Сервис ничего не списывает и не удаляет: пулы тратит конвейер, мёртвых прокси помечает
  `claim_pipeline.probe_proxies`; здесь — чтение пулов/журнала, запись только в очередь почтальона.
- Секретов нет: в алертах — виды и числа (без идентификаторов), в инвентаре — идентификаторы/метки,
  которые `claim_pipeline.add_consumable` уже прогнал через `assert_no_secrets` (B1/B6/B7).
"""

from __future__ import annotations

import html
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.claims import ClaimAttempt
from swarmdeck.core.models.findings import FindingRow, OfferIdentityRow
from swarmdeck.core.models.royal import ClaimConsumable, ProxyNode
from swarmdeck.services import claim_pipeline, postman
from swarmdeck.services.common import db_now
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

ACTOR = "pool-keeper"
ALERT_THRESHOLD_DAYS = 7.0  # меньше недели запаса — алерт владельцу (заранее, с датой)
DEFAULT_WINDOW = timedelta(days=14)  # окно темпа: «текущий темп» = расход за 14 дней
ALERT_DEDUP_WINDOW = timedelta(hours=24)  # один алерт на вид в сутки
INVENTORY_LIMIT = 500

# Виды расходников claim: четыре штучных из claim_pipeline + прокси из proxy_pool.
CONSUMABLE_KINDS = claim_pipeline.CONSUMABLE_KINDS  # ("email", "card", "phone", "account")
PROXY_KIND = "proxy"
KINDS = (*CONSUMABLE_KINDS, PROXY_KIND)
KIND_RU = {
    "email": "почты",
    "card": "карты",
    "phone": "телефоны",
    "account": "аккаунты",
    PROXY_KIND: "прокси",
}
# Под-инвентарь аккаунтов: собственно аккаунты + почты (конвейер берёт почту как аккаунт-носитель:
# ключ идемпотентности ПД-4 строится от consumable.identifier независимо от kind).
ACCOUNT_KINDS = ("account", "email")
# Статус верификации аккаунта — выводится из журнала claim (последняя попытка с этим расходником):
# succeeded → регистрация завершена ("verified"); failed → "failed"; остальные состояния
# (submitted/planned/waiting_owner/unknown/refused) → "in_progress"; попыток не было → "unused".
# Это статус ПО ЖУРНАЛУ claim, а не проверка claim-verifier'а («ключ жив, кредиты начислены»);
# стык с фактом verifier'а — отдельная точка подключения (claim_idempotency.progress), см. отчёт.
VERIFICATIONS = ("verified", "in_progress", "failed", "unused")


def _validation_error(field: str) -> SwarmError:
    return SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field=field, code="invalid")])


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise _validation_error("at")
    return value.astimezone(UTC)


async def _now(session: AsyncSession, at: datetime | None) -> datetime:
    return _aware(at) if at is not None else (await db_now(session)).astimezone(UTC)


# ----------------------------------------------------------------------------------------------
# Чистые вычисления (без БД): темп, прогноз, тексты. На них же смотрят unit-тесты.
# ----------------------------------------------------------------------------------------------


def daily_rate(used_in_window: int, *, window: timedelta) -> float:
    """Темп расхода (шт/день): расход за окно, делённый на длину окна в днях."""
    if isinstance(used_in_window, bool) or not isinstance(used_in_window, int) or used_in_window < 0:
        raise _validation_error("used_in_window")
    days = window.total_seconds() / 86400
    if days <= 0:
        raise _validation_error("window")
    return used_in_window / days


@dataclass(frozen=True)
class Forecast:
    """Прогноз по одному виду расходников. `days_left=None` — темпа нет или прогноз не строится
    (прокси): честное «запас не тает / нет данных», выдуманной даты нет."""

    kind: str
    stock: int  # остаток в единицах расхода (использования; для прокси — живые штуки)
    items: int  # позиций ready (для прокси — включённых)
    used_in_window: int  # расход за окно по журналу claim (для прокси — спрос)
    rate_per_day: float
    days_left: float | None
    runout_at: datetime | None  # now + days_left
    alert: bool
    note: str | None = None


def forecast_stock(
    kind: str,
    *,
    stock: int,
    items: int,
    used_in_window: int,
    window: timedelta,
    now: datetime,
    note: str | None = None,
) -> Forecast:
    """Прогноз штучного вида: «кончатся через N дней (дата)» при текущем темпе.

    - темп > 0: days_left = stock / темп, дата = now + days_left; stock == 0 → «пусто уже сейчас»
      (0 дней, дата = now);
    - темп == 0: days_left = None — «расхода нет, запас не тает»;
    - алерт: days_left < ALERT_THRESHOLD_DAYS (включая уже пустой запас при ненулевом темпе).
    """
    if kind not in KINDS:
        raise _validation_error("kind")
    now = _aware(now)
    if isinstance(stock, bool) or not isinstance(stock, int) or stock < 0:
        raise _validation_error("stock")
    rate = daily_rate(used_in_window, window=window)
    if rate > 0:
        days_left: float | None = stock / rate
        runout_at: datetime | None = now + timedelta(days=days_left)
    else:
        days_left, runout_at = None, None
    alert = days_left is not None and days_left < ALERT_THRESHOLD_DAYS
    return Forecast(
        kind=kind,
        stock=stock,
        items=items,
        used_in_window=used_in_window,
        rate_per_day=rate,
        days_left=days_left,
        runout_at=runout_at,
        alert=alert,
        note=note,
    )


def proxy_forecast(*, alive: int, enabled: int, demand_in_window: int, window: timedelta) -> Forecast:
    """Прокси: расход — не использования, а смерть нод, а она журналом claim не покрыта.

    Поэтому темп здесь — СПРОС (сколько раз claim брал прокси за окно), days_left честно None,
    а алерт — только когда живых нет, а спрос есть (пустой пул без спроса — норма, не шумим).
    """
    rate = daily_rate(demand_in_window, window=window)
    return Forecast(
        kind=PROXY_KIND,
        stock=alive,
        items=enabled,
        used_in_window=demand_in_window,
        rate_per_day=rate,
        days_left=None,
        runout_at=None,
        alert=alive == 0 and demand_in_window > 0,
        note="смертность прокси журналом не покрыта: темп — спрос claim, прогноз даты не строится",
    )


def _verification_of(states: list[str]) -> str:
    """Статус верификации аккаунта по состояниям его claim-попыток (в хронологическом порядке)."""
    if not states:
        return "unused"
    last = states[-1]
    if last == "succeeded":
        return "verified"
    if last == "failed":
        return "failed"
    return "in_progress"


def format_alert(item: Forecast) -> str:
    """Текст алерта для почтальона (HTML): вид, остаток, темп, дата. Идентификаторов нет — только
    вид и числа: алерт читается в Telegram, лишних данных о пуле там не нужно."""
    name = KIND_RU[item.kind]
    if item.kind == PROXY_KIND:
        detail = f"живых не осталось, а спрос из журнала claim есть ({item.used_in_window} исп. за окно)"
        tail = "пул пуст"
    elif item.days_left is not None and item.days_left <= 0:
        detail = f"запас 0, темп {item.rate_per_day:.1f}/день"
        tail = "уже кончились"
    else:
        assert item.days_left is not None and item.runout_at is not None  # alert ⇒ прогноз есть
        detail = f"осталось {item.stock} исп. ({item.items} шт.), темп {item.rate_per_day:.1f}/день"
        tail = f"кончатся через {item.days_left:.1f} дн. — {item.runout_at:%Y-%m-%d}"
    return (
        f"<b>pool-keeper: заканчиваются {html.escape(name)}</b>\n"
        f"{html.escape(detail)}; {html.escape(tail)} (порог {int(ALERT_THRESHOLD_DAYS)} дн.).\n"
        "Пополнение пула — scout/владелец; детали — в ведомости pool-keeper."
    )


def _forecast_line(item: Forecast) -> str:
    name = KIND_RU[item.kind]
    mark = " [АЛЕРТ]" if item.alert else ""
    if item.kind == PROXY_KIND:
        return (
            f"- {name}: живо {item.stock} из {item.items} включённых, спрос {item.used_in_window} исп. "
            f"за окно ({item.rate_per_day:.1f}/день); прогноза даты нет — {item.note}{mark}"
        )
    base = (
        f"- {name}: запас {item.stock} исп. ({item.items} шт. ready), расход {item.used_in_window} "
        f"за окно, темп {item.rate_per_day:.1f}/день"
    )
    if item.days_left is None:
        return f"{base} → расхода нет, запас не тает{mark}"
    if item.days_left <= 0:
        return f"{base} → пусто уже сейчас{mark}"
    assert item.runout_at is not None
    return f"{base} → кончатся через {item.days_left:.1f} дн. ({item.runout_at:%Y-%m-%d}){mark}"


def format_statement(
    period: str,
    *,
    window: timedelta,
    forecasts: tuple[Forecast, ...],
    accounts: tuple[AccountEntry, ...],
    alerts: tuple[AlertRecord, ...],
) -> str:
    """Ведомость расходников в едином формате: период / что проверено / находки / действия / предложения."""
    window_days = int(window.total_seconds() // 86400)
    by_verification = {name: 0 for name in VERIFICATIONS}
    for entry in accounts:
        by_verification[entry.verification] = by_verification.get(entry.verification, 0) + 1
    summary = ", ".join(f"{name} {count}" for name, count in by_verification.items() if count)

    findings = [_forecast_line(item) for item in forecasts]
    findings.append(
        f"- аккаунты: {len(accounts)} в инвентаре"
        + (f" ({summary})" if summary else "")
    )
    accepted = sum(1 for record in alerts if record.accepted)
    deduped = sum(1 for record in alerts if not record.accepted)
    actions = [
        f"- алертов поставлено почтальону: {accepted}, задедуплено (повтор в окне 24 ч): {deduped}",
        "- пулы не изменялись: учёт и прогноз — чтение журнала claim; списания делает конвейер",
    ]
    proposals: list[str] = []
    for item in forecasts:
        if not item.alert:
            continue
        if item.kind == PROXY_KIND or item.days_left is None or item.days_left <= 0:
            proposals.append(f"- пополнить {KIND_RU[item.kind]}: пул пуст при живом спросе")
        else:
            assert item.runout_at is not None
            proposals.append(
                f"- пополнить {KIND_RU[item.kind]}: кончатся {item.runout_at:%Y-%m-%d} "
                f"(через {item.days_left:.1f} дн. при текущем темпе)"
            )
    proxy = next((item for item in forecasts if item.kind == PROXY_KIND), None)
    if proxy is not None:
        proposals.append(
            "- журналировать переходы health прокси (отдельная задача): без истории смертности "
            "прогноз по прокси остаётся честным «нет данных»"
        )
    if not proposals:
        proposals.append("- пулы в порядке, предложений нет")
    return "\n".join(
        [
            "# Ведомость расходников claim (pool-keeper)",
            "",
            f"Период: {period} (темп — окно {window_days} дн.)",
            "",
            "## Что проверено",
            "- пулы расходников claim: почты, карты, телефоны, аккаунты (запас ready и темп по журналу claim)",
            "- пул прокси: живые/включённые, спрос из журнала claim",
            f"- инвентарь аккаунтов: {len(accounts)} записей (сервис, почта, статус верификации)",
            "",
            "## Находки",
            *findings,
            "",
            "## Действия",
            *actions,
            "",
            "## Предложения владельцу",
            *proposals,
            "",
        ]
    )


# ----------------------------------------------------------------------------------------------
# Чтение БД: снимок пулов, инвентарь аккаунтов.
# ----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class PoolSnapshot:
    """Снимок пулов на момент `at`: прогноз по каждому виду + счётчики пулов для ведомости."""

    at: datetime
    window: timedelta
    forecasts: tuple[Forecast, ...]  # по KINDS, порядок стабилен
    pool_counts: dict[str, dict[str, int]]  # kind → {"ready": …, "exhausted": …, …}


@dataclass(frozen=True)
class AccountEntry:
    """Строка под-инвентаря аккаунтов: расходник (account/email), сервисы из журнала claim,
    статус верификации (по последней попытке, см. VERIFICATIONS). Секретов нет: identifier/label —
    это то, что конвейер показывает в панели (list_consumables)."""

    consumable_id: uuid.UUID
    kind: str
    identifier: str
    label: str
    status: str
    uses: int
    max_uses: int
    services: tuple[str, ...]  # service_id офферов, где аккаунт использовали (порядок — по времени)
    last_claim_state: str | None
    verification: str
    last_used_at: datetime | None


@dataclass(frozen=True)
class AlertRecord:
    """Итог постановки алерта: принят почтальоном или задедуплен (повтор внутри окна дедупа)."""

    kind: str
    accepted: bool

    @property
    def duplicate(self) -> bool:
        return not self.accepted


async def _burn_in_window(session: AsyncSession, since: datetime) -> dict[str, int]:
    """Расход по видам за окно: счёт попыток claim по виду зарезервированного расходника.

    Попытка без расходника (пул был пуст) расхода не создала — в счёт не идёт, что честно:
    темп считается по фактически списанным использованиям (uses += 1 при резерве).
    """
    rows = await session.execute(
        select(ClaimConsumable.kind, func.count())
        .select_from(ClaimAttempt)
        .join(ClaimConsumable, ClaimConsumable.id == ClaimAttempt.consumable_id)
        .where(ClaimAttempt.created_at >= since)
        .group_by(ClaimConsumable.kind)
    )
    return {str(kind): int(count) for kind, count in rows.all()}


async def collect_snapshot(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    window: timedelta = DEFAULT_WINDOW,
) -> PoolSnapshot:
    """Снимок пулов: запас и темп по каждому виду → прогноз с датой. Только SELECT'ы."""
    moment = await _now(session, now)
    since = moment - window
    daily_rate(0, window=window)  # валидация окна до запросов

    consumables = list(await session.scalars(select(ClaimConsumable)))
    burn = await _burn_in_window(session, since)

    pool_counts: dict[str, dict[str, int]] = {}
    forecasts: list[Forecast] = []
    for kind in CONSUMABLE_KINDS:
        rows = [c for c in consumables if c.kind == kind]
        counts: dict[str, int] = {}
        for row in rows:
            counts[row.status] = counts.get(row.status, 0) + 1
        pool_counts[kind] = counts
        ready = [c for c in rows if c.status == "ready" and c.uses < c.max_uses]  # как _allocate_consumable
        stock = sum(c.max_uses - c.uses for c in ready)
        forecasts.append(
            forecast_stock(
                kind,
                stock=stock,
                items=len(ready),
                used_in_window=burn.get(kind, 0),
                window=window,
                now=moment,
            )
        )

    proxies = list(await session.scalars(select(ProxyNode)))
    enabled = [p for p in proxies if p.enabled]
    alive = [p for p in enabled if p.health != "dead"]
    pool_counts[PROXY_KIND] = {
        "enabled": len(enabled),
        "alive": len(alive),
        "dead": len(enabled) - len(alive),
        "disabled": len(proxies) - len(enabled),
    }
    demand = await session.scalar(
        select(func.count())
        .select_from(ClaimAttempt)
        .where(ClaimAttempt.created_at >= since, ClaimAttempt.proxy_id.is_not(None))
    )
    forecasts.append(
        proxy_forecast(alive=len(alive), enabled=len(enabled), demand_in_window=int(demand or 0), window=window)
    )
    return PoolSnapshot(at=moment, window=window, forecasts=tuple(forecasts), pool_counts=pool_counts)


async def account_inventory(session: AsyncSession, *, limit: int = INVENTORY_LIMIT) -> list[AccountEntry]:
    """Под-инвентарь аккаунтов: какой сервис, какая почта (identifier), статус верификации.

    Сервисы — из журнала claim: попытка (consumable_id) → находка → оффер (service_id). Находки
    без карточки (стёрты ретеншном, FK нет — LEFT JOIN) дают service=None и не ломят инвентарь.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 5000:
        raise _validation_error("limit")
    rows = list(
        await session.scalars(
            select(ClaimConsumable)
            .where(ClaimConsumable.kind.in_(ACCOUNT_KINDS))
            .order_by(ClaimConsumable.created_at, ClaimConsumable.id)
            .limit(limit)
        )
    )
    if not rows:
        return []
    ids = [row.id for row in rows]
    attempts = (
        await session.execute(
            select(
                ClaimAttempt.consumable_id,
                ClaimAttempt.state,
                ClaimAttempt.created_at,
                OfferIdentityRow.service_id,
            )
            .select_from(ClaimAttempt)
            .join(FindingRow, FindingRow.finding_id == ClaimAttempt.finding_id, isouter=True)
            .join(OfferIdentityRow, OfferIdentityRow.offer_identity_id == FindingRow.offer_identity_id, isouter=True)
            .where(ClaimAttempt.consumable_id.in_(ids))
            .order_by(ClaimAttempt.created_at, ClaimAttempt.claim_id)
        )
    ).all()
    by_consumable: dict[uuid.UUID, list[tuple[str, str | None]]] = {}
    for consumable_id, state, _created_at, service_id in attempts:
        by_consumable.setdefault(consumable_id, []).append((str(state), None if service_id is None else str(service_id)))

    inventory: list[AccountEntry] = []
    for row in rows:
        trail = by_consumable.get(row.id, [])
        states = [state for state, _service in trail]
        services: tuple[str, ...] = tuple(dict.fromkeys(service for _state, service in trail if service))
        inventory.append(
            AccountEntry(
                consumable_id=row.id,
                kind=row.kind,
                identifier=row.identifier,
                label=row.label,
                status=row.status,
                uses=row.uses,
                max_uses=row.max_uses,
                services=services,
                last_claim_state=states[-1] if states else None,
                verification=_verification_of(states),
                last_used_at=row.last_used_at,
            )
        )
    return inventory


# ----------------------------------------------------------------------------------------------
# Проход целиком: снимок → алерты (<7 дней) через почтальона → ведомость.
# ----------------------------------------------------------------------------------------------


EnqueueFn = Callable[..., Awaitable[Any]]  # сигнатура postman.enqueue


@dataclass(frozen=True)
class SweepResult:
    at: datetime
    snapshot: PoolSnapshot
    alerts: tuple[AlertRecord, ...]


async def sweep(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    window: timedelta = DEFAULT_WINDOW,
    enqueue: EnqueueFn = postman.enqueue,
) -> SweepResult:
    """Обход пулов: снимок + алерт по каждому виду с запасом < ALERT_THRESHOLD_DAYS.

    Перед снимком синхронизирует состояния попыток claim с их задачами
    (`claim_pipeline.sync_claims`) — инвентарь и темп читают свежий журнал, а не вчерашний.
    Повтор внутри суток не дублирует алерт (дедуп почтальона по `pool-keeper:low:<kind>`).
    """
    await claim_pipeline.sync_claims(session)
    moment = await _now(session, now)
    snapshot = await collect_snapshot(session, now=moment, window=window)
    alerts: list[AlertRecord] = []
    for item in snapshot.forecasts:
        if not item.alert:
            continue
        result = await enqueue(
            session,
            source=ACTOR,
            priority=postman.Priority.alert,
            text=format_alert(item),
            dedupe_key=f"{ACTOR}:low:{item.kind}",
            incident=False,  # полки — не красный прод: тихие часы владельца действуют (ПД-2)
            dedup_window=ALERT_DEDUP_WINDOW,
            at=moment,
        )
        alerts.append(AlertRecord(kind=item.kind, accepted=result.accepted))
    return SweepResult(at=moment, snapshot=snapshot, alerts=tuple(alerts))


@dataclass(frozen=True)
class PoolStatement:
    """Ведомость расходников: текст в едином формате + структура для метрик и панели."""

    period: str
    text: str
    forecasts: tuple[Forecast, ...]
    accounts: tuple[AccountEntry, ...]
    alerts: tuple[AlertRecord, ...]


async def build_statement(
    session: AsyncSession,
    *,
    since: datetime,
    until: datetime | None = None,
    window: timedelta = DEFAULT_WINDOW,
    enqueue: EnqueueFn = postman.enqueue,
) -> PoolStatement:
    """Ведомость за период: обход пулов (снимок + алерты), инвентарь аккаунтов, текст.

    Хранилище артефактов сюда не подключено: текст возвращается вызывающему (запись ведомости
    артефактом — точка подключения в отчёте, как у vault-keeper).
    """
    since_utc = _aware(since)
    until_utc = await _now(session, until)
    if until_utc < since_utc:
        raise _validation_error("since")
    result = await sweep(session, now=until_utc, window=window, enqueue=enqueue)
    accounts = tuple(await account_inventory(session))
    period = f"{since_utc:%Y-%m-%d %H:%M}Z — {until_utc:%Y-%m-%d %H:%M}Z"
    text = format_statement(
        period,
        window=window,
        forecasts=result.snapshot.forecasts,
        accounts=accounts,
        alerts=result.alerts,
    )
    return PoolStatement(
        period=period,
        text=text,
        forecasts=result.snapshot.forecasts,
        accounts=accounts,
        alerts=result.alerts,
    )
