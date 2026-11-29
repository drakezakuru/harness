"""VAULT-KEEPER: реестр добытых ключей — состояния жив/умирает/умер, план проверок живости,
сигнал ротации для resolver и ведомость «добыто/живо/умирает/умерло».

Роль vault-keeper (Тир 4, `архитектура/РОЛИ-2026-10-17.md`; сид — `agents/prompts/role__vault-keeper.md`)
формулирует ведомость и предложения; сервис — механика без LLM и без LLM-вызовов:

- состояние ключа ВЫВОДИТСЯ из локальных метаданных (`expires_at`, `health` по результатам
  проверок, квота → `exhausted`, очищенный секрет), а не хранится: ничего не удаляется и не
  переписывается, переходы помечаются записями `credential_audit` (append-only);
- план проверок — по свежести: чем ближе истечение срока, тем чаще проверка; сами проверки
  выполняет доверенный исполнитель в ИЗОЛИРОВАННОЙ среде (B45/B48), здесь секрет не читается —
  в плане и ведомости только id, provider, mask и отпечаток (secret_hmac), никогда значение;
- мёртвый ключ помечается состоянием и получает запись-сигнал `vault_rotation_signal` в
  `credential_audit` (machine-readable для event-bus: «ключ умер → ротация в resolver»);
  resolver (`gateway/db_sources.py`) исключает мёртвые и истёкшие ключи из выдачи сам,
  сигнал нужен зависимым процессам (доклейм scout'ом, ведомости, панель);
- результат проверки из изолированной среды заносится через `apply_check_result` —
  обёртку `credentials.record_check_result` с `live_environment=False`.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import assert_no_secrets
from swarmdeck.core.models.credentials import (
    CredentialAuditRow,
    CredentialCheckRow,
    CredentialRow,
)
from swarmdeck.services import credentials, events
from swarmdeck.services.common import db_now
from swarmdeck.wire.c08_outbox import EntityType, EventType
from swarmdeck.wire.c18_credentials import CredentialPurpose
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError, error_from_guard

ACTOR = "vault-keeper"
DEFAULT_ZONE = "harvested"
ZONES = frozenset({"harvested", "owner"})

ACTION_STATE_MARKED = "vault_state_marked"
ACTION_ROTATION_SIGNAL = "vault_rotation_signal"

# Окна и интервалы проверок: чем ближе истечение срока, тем чаще проверка.
DYING_WINDOW = timedelta(days=3)  # срок кончается — ключ «умирает», даже если проверки зелёные
INTERVAL_IMMEDIATE = timedelta(0)  # ни разу не проверен — первым же прогоном
INTERVAL_URGENT = timedelta(hours=1)  # сутки до срока или «умирает»
INTERVAL_SOON = timedelta(hours=6)  # ≤ DYING_WINDOW до срока
INTERVAL_WEEK = timedelta(hours=12)  # ≤ 7 суток до срока
INTERVAL_REGULAR = timedelta(hours=24)  # срока нет или он дальше недели

DUE_LIMIT = 50
_REASON_EXPIRED = "срок действия истёк"
_REASON_EXPIRES_SOON = "срок действия на исходе"
_REASON_HEALTH_DEAD = "проверка: ключ мёртв"
_REASON_HEALTH_EXHAUSTED = "квота исчерпана"
_REASON_HEALTH_TRANSIENT = "проверка: временные сбои"
_REASON_SECRET_CLEARED = "секрет очищен"


class VaultState(StrEnum):
    """Состояние добытых ключей в реестре: жив / умирает / умер."""

    alive = "alive"
    dying = "dying"
    dead = "dead"


def _validation_error(field: str) -> SwarmError:
    return SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field=field, code="invalid")])


def _require_actor(actor_id: str) -> None:
    if not isinstance(actor_id, str) or not actor_id or len(actor_id) > 128:
        raise _validation_error("actor_id")
    try:
        assert_no_secrets({"actor_id": actor_id})
    except GuardViolation as violation:
        raise error_from_guard(violation) from None


def _zone(zone: str) -> str:
    if zone not in ZONES:
        raise _validation_error("zone")
    return zone


def _safe_details(details: dict[str, object]) -> dict[str, object]:
    try:
        assert_no_secrets(details, rule="B7")
    except GuardViolation as violation:
        raise error_from_guard(violation) from None
    return details


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise _validation_error("at")
    return value.astimezone(UTC)


def derive_state(
    *,
    health: str,
    expires_at: datetime | None,
    secret_present: bool,
    now: datetime,
) -> tuple[VaultState, tuple[str, ...]]:
    """Состояние из локальных метаданных: (состояние, причины). Чистая функция — для тестов и реестра.

    Умер: проверки говорят «мёртв» или «квота исчерпана», срок вышел, секрет очищен.
    Умирает: временные сбои по последней проверке или срок кончается в окне DYING_WINDOW.
    Жив: всё остальное (непроверенный — тоже «жив», но уходит в план проверки первым).
    """
    now = _aware(now)
    reasons: list[str] = []
    if not secret_present:
        reasons.append(_REASON_SECRET_CLEARED)
    if health == "dead":
        reasons.append(_REASON_HEALTH_DEAD)
    if health == "exhausted":
        reasons.append(_REASON_HEALTH_EXHAUSTED)
    if expires_at is not None and expires_at.astimezone(UTC) <= now:
        reasons.append(_REASON_EXPIRED)
    if reasons:
        return VaultState.dead, tuple(reasons)
    if health == "transient":
        reasons.append(_REASON_HEALTH_TRANSIENT)
    if expires_at is not None and expires_at.astimezone(UTC) <= now + DYING_WINDOW:
        reasons.append(_REASON_EXPIRES_SOON)
    if reasons:
        return VaultState.dying, tuple(reasons)
    return VaultState.alive, ()


def check_interval(
    *,
    state: VaultState,
    health: str,
    expires_at: datetime | None,
    now: datetime,
) -> timedelta | None:
    """Как часто проверять ключ: чем ближе истечение, тем чаще. Мёртвых не проверяем (None).

    Чистая функция. Порядок: срок важнее здоровья — умирающий по сроку проверяется чаще,
    чем «живой» без срока; unverified без срока — немедленно.
    """
    now = _aware(now)
    if state is VaultState.dead:
        return None
    if expires_at is not None:
        left = expires_at.astimezone(UTC) - now
        if left <= timedelta(days=1):
            return INTERVAL_URGENT
        if left <= DYING_WINDOW:
            return INTERVAL_SOON
        if left <= timedelta(days=7):
            return INTERVAL_WEEK
    if state is VaultState.dying:
        return INTERVAL_URGENT
    if health == "unverified":
        return INTERVAL_IMMEDIATE
    return INTERVAL_REGULAR


@dataclass(frozen=True, slots=True)
class VaultEntry:
    """Строка реестра: masked-представление ключа и выведенное состояние. Значения секрета здесь нет."""

    credential_id: uuid.UUID
    provider: str
    mask: str
    label: str
    zone: str
    state: VaultState
    health: str
    state_reasons: tuple[str, ...]
    expires_at: datetime | None
    harvested_at: datetime | None
    manual_enabled: bool
    last_checked_at: datetime | None
    fingerprint: str | None  # hex отпечатка (secret_hmac), не значение
    check_overdue: bool


@dataclass(frozen=True, slots=True)
class CheckPlanItem:
    """Элемент плана проверки живости для доверенного исполнителя (изолированная среда, B45/B48)."""

    credential_id: uuid.UUID
    provider: str
    mask: str
    fingerprint: str | None
    reason: str  # unverified | dying | expires_soon | regular
    interval: timedelta  # с какой периодичностью ключ проверяется
    due_since: datetime  # с какого момента проверка уже должна была пройти


@dataclass(frozen=True, slots=True)
class StateTransition:
    credential_id: uuid.UUID
    provider: str
    mask: str
    previous: VaultState | None  # None — ключ ещё не был помечен (первый обход)
    current: VaultState
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RotationSignal:
    """Сигнал ротации: мёртвый ключ → resolver перестаёт выдавать, event-bus запускает замену."""

    credential_id: uuid.UUID
    provider: str
    mask: str
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SweepResult:
    zone: str
    at: datetime
    entries: tuple[VaultEntry, ...]
    transitions: tuple[StateTransition, ...]
    signals: tuple[RotationSignal, ...]


@dataclass(frozen=True, slots=True)
class VaultStatement:
    """Ведомость «добыто/живо/умирает/умерло» в едином формате + счётчики для метрик роли."""

    period: str
    text: str
    harvested: int  # добыто за период
    checked: int  # результатов проверок за период
    alive: int
    dying: int
    dead: int
    due: int  # проверок должно пройти сейчас
    transitions: tuple[StateTransition, ...]
    signals: tuple[RotationSignal, ...]


async def _now(session: AsyncSession, at: datetime | None) -> datetime:
    return _aware(at) if at is not None else (await db_now(session)).astimezone(UTC)


async def _credentials(session: AsyncSession, zone: str, *, lock: bool = False) -> list[CredentialRow]:
    stmt = (
        select(CredentialRow)
        .where(CredentialRow.zone == zone)
        .order_by(CredentialRow.created_at, CredentialRow.credential_id)
    )
    if lock:
        stmt = stmt.with_for_update()
    return list(await session.scalars(stmt))


async def _last_checks(session: AsyncSession, credential_ids: list[uuid.UUID]) -> dict[uuid.UUID, datetime]:
    """Время последней проверки по каждому ключу (любой метод/исполнитель)."""
    if not credential_ids:
        return {}
    rows = await session.execute(
        select(CredentialCheckRow.credential_id, func.max(CredentialCheckRow.checked_at))
        .where(CredentialCheckRow.credential_id.in_(credential_ids))
        .group_by(CredentialCheckRow.credential_id)
    )
    return {credential_id: checked_at for credential_id, checked_at in rows.all()}


async def _marked_states(session: AsyncSession, credential_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    """Последнее помеченное vault-keeper'ом состояние по каждому ключу (из append-only аудита)."""
    if not credential_ids:
        return {}
    rows = await session.execute(
        select(CredentialAuditRow.credential_id, CredentialAuditRow.details)
        .where(
            CredentialAuditRow.action == ACTION_STATE_MARKED,
            CredentialAuditRow.credential_id.in_(credential_ids),
        )
        .order_by(CredentialAuditRow.credential_id, CredentialAuditRow.created_at.desc(), CredentialAuditRow.audit_id.desc())
    )
    marked: dict[uuid.UUID, str] = {}
    for credential_id, details in rows.all():
        if credential_id in marked:
            continue
        target = (details or {}).get("to")
        if isinstance(target, str):
            marked[credential_id] = target
    return marked


def _fingerprint(row: CredentialRow) -> str | None:
    return None if row.secret_hmac is None else row.secret_hmac.hex()


def _entry(row: CredentialRow, *, now: datetime, last_checked_at: datetime | None) -> VaultEntry:
    state, reasons = derive_state(
        health=row.health,
        expires_at=row.expires_at,
        secret_present=row.secret_ciphertext is not None,
        now=now,
    )
    interval = check_interval(state=state, health=row.health, expires_at=row.expires_at, now=now)
    overdue = interval is not None and (
        last_checked_at is None or last_checked_at.astimezone(UTC) + interval <= now
    )
    return VaultEntry(
        credential_id=row.credential_id,
        provider=row.provider,
        mask=row.mask,
        label=row.label,
        zone=row.zone,
        state=state,
        health=row.health,
        state_reasons=reasons,
        expires_at=row.expires_at,
        harvested_at=row.harvested_at,
        manual_enabled=row.manual_enabled,
        last_checked_at=last_checked_at,
        fingerprint=_fingerprint(row),
        check_overdue=overdue,
    )


async def registry(session: AsyncSession, *, zone: str = DEFAULT_ZONE, at: datetime | None = None) -> list[VaultEntry]:
    """Весь реестр зоны с выведенными состояниями: чтение без блокировок и без записей."""
    zone = _zone(zone)
    now = await _now(session, at)
    rows = await _credentials(session, zone)
    checks = await _last_checks(session, [row.credential_id for row in rows])
    return [_entry(row, now=now, last_checked_at=checks.get(row.credential_id)) for row in rows]


async def due_checks(
    session: AsyncSession,
    *,
    zone: str = DEFAULT_ZONE,
    at: datetime | None = None,
    limit: int = DUE_LIMIT,
) -> list[CheckPlanItem]:
    """План проверок живости: кому пора проверяться, как часто и почему. Мёртвые не проверяются.

    Исполнитель плана — доверенный сервис проверки в изолированной среде; этот сервис значений
    секретов не читает: в элементе плана только id, provider, mask и отпечаток.
    """
    zone = _zone(zone)
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
        raise _validation_error("limit")
    now = await _now(session, at)
    entries = await registry(session, zone=zone, at=now)
    plan: list[CheckPlanItem] = []
    for entry in entries:
        if entry.state is VaultState.dead or not entry.check_overdue:
            continue
        interval = check_interval(state=entry.state, health=entry.health, expires_at=entry.expires_at, now=now)
        assert interval is not None  # не dead → интервал есть
        if entry.last_checked_at is None:
            due_since = entry.harvested_at or now
        else:
            due_since = entry.last_checked_at.astimezone(UTC) + interval
        if entry.health == "unverified":
            reason = "unverified"
        elif entry.state is VaultState.dying:
            reason = "dying"
        elif entry.expires_at is not None:
            reason = "expires_soon"
        else:
            reason = "regular"
        plan.append(
            CheckPlanItem(
                credential_id=entry.credential_id,
                provider=entry.provider,
                mask=entry.mask,
                fingerprint=entry.fingerprint,
                reason=reason,
                interval=interval,
                due_since=due_since,
            )
        )
    # самые просроченные — первыми; при равенстве — детерминированно по id
    plan.sort(key=lambda item: (item.due_since, str(item.credential_id)))
    return plan[:limit]


async def apply_check_result(
    session: AsyncSession,
    credential_id: uuid.UUID | str,
    availability: str,
    *,
    actor_id: str,
    source_id: uuid.UUID | str | None = None,
    operation_id: uuid.UUID | None = None,
    expected_revision: str | int | None = None,
):
    """Заносит результат проверки из ИЗОЛИРОВАННОЙ среды (доверенный исполнитель плана проверок).

    `live_environment=False`: проверка добытых ключей никогда не идёт на живой системе (B45/B48).
    Секрет исполнитель читает сам через `credentials.read_secret_for_dispatch` с purpose
    `credential_check` — vault-keeper значения не трогает.
    """
    _require_actor(actor_id)
    return await credentials.record_check_result(
        session,
        credential_id,
        availability,
        actor_id=actor_id,
        purpose=CredentialPurpose.credential_check,
        method="liveness",
        source_id=source_id,
        operation_id=operation_id,
        expected_revision=expected_revision,
        owner_controlled=False,
        selected_owner_request=False,
        live_environment=False,
    )


def _audit(
    session: AsyncSession,
    row: CredentialRow,
    *,
    actor_id: str,
    action: str,
    details: dict[str, object],
) -> None:
    session.add(
        CredentialAuditRow(
            audit_id=uuid.uuid4(),
            credential_id=row.credential_id,
            source_id=None,
            actor_id=actor_id,
            context_kind="service",
            action=action,
            purpose="vault",
            outcome="success",
            credential_revision=row.revision,
            secret_version=row.secret_version,
            source_revision=None,
            run_id=None,
            operation_id=None,
            details=_safe_details(details),
        )
    )


async def sweep(
    session: AsyncSession,
    *,
    zone: str = DEFAULT_ZONE,
    at: datetime | None = None,
    actor_id: str = ACTOR,
) -> SweepResult:
    """Обход реестра: перевывод состояний, пометка переходов аудитом, сигнал ротации на смерть.

    Ничего не удаляет и не переписывает в самих ключах: `health` меняет только доверенный
    исполнитель проверок (`apply_check_result`), здесь — только append-only пометки.
    Идемпотентен: состояние не изменилось — записей нет, сигнал ротации не дублируется.
    """
    zone = _zone(zone)
    _require_actor(actor_id)
    now = await _now(session, at)
    rows = await _credentials(session, zone, lock=True)
    ids = [row.credential_id for row in rows]
    checks = await _last_checks(session, ids)
    marked = await _marked_states(session, ids)
    entries: list[VaultEntry] = []
    transitions: list[StateTransition] = []
    signals: list[RotationSignal] = []
    for row in rows:
        entry = _entry(row, now=now, last_checked_at=checks.get(row.credential_id))
        entries.append(entry)
        previous_raw = marked.get(row.credential_id)
        previous = VaultState(previous_raw) if previous_raw in set(item.value for item in VaultState) else None
        if previous is entry.state:
            continue
        transition = StateTransition(
            credential_id=row.credential_id,
            provider=row.provider,
            mask=row.mask,
            previous=previous,
            current=entry.state,
            reasons=entry.state_reasons,
        )
        transitions.append(transition)
        _audit(
            session,
            row,
            actor_id=actor_id,
            action=ACTION_STATE_MARKED,
            details={
                "from": previous.value if previous is not None else None,
                "to": entry.state.value,
                "reasons": list(entry.state_reasons),
                "provider": row.provider,
                "mask": row.mask,
                "fingerprint": _fingerprint(row),
            },
        )
        if entry.state is VaultState.dead:
            # Сигнал ротации: resolver исключает мёртвый/истёкший ключ из выдачи сам (health/expires_at),
            # запись — для event-bus («ключ умер → ротация в resolver», доклейм scout'ом) и ведомостей.
            signal = RotationSignal(
                credential_id=row.credential_id,
                provider=row.provider,
                mask=row.mask,
                reasons=entry.state_reasons,
            )
            signals.append(signal)
            _audit(
                session,
                row,
                actor_id=actor_id,
                action=ACTION_ROTATION_SIGNAL,
                details={
                    "signal": "rotate",
                    "reasons": list(entry.state_reasons),
                    "provider": row.provider,
                    "mask": row.mask,
                    "fingerprint": _fingerprint(row),
                    "resolver_note": "resolver выдаёт только health=healthy без истёкшего срока — ключ уже вне выдачи",
                },
            )
            await events.emit(
                session,
                events.DomainEvent(
                    event_type=EventType.credential_changed.value,
                    entity_type=EntityType.credential.value,
                    entity_id=row.credential_id,
                    entity_revision=row.revision,
                    correlation_id=uuid.uuid4(),
                    payload={"invalidate": True, "reason": "changed"},
                    consumers=("jsonl",),  # машинный след для event-bus; владельца не дёргаем (смерть owner-ключей алертит шлюз)
                ),
            )
    return SweepResult(
        zone=zone,
        at=now,
        entries=tuple(entries),
        transitions=tuple(transitions),
        signals=tuple(signals),
    )


def format_statement(
    period: str,
    *,
    harvested: int,
    checked: int,
    alive: int,
    dying: int,
    dead: int,
    due: int,
    transitions: tuple[StateTransition, ...] = (),
    signals: tuple[RotationSignal, ...] = (),
) -> str:
    """Ведомость хранилища в едином формате: период / что проверено / находки / действия / предложения."""
    findings = [
        f"- добыто за период: {harvested}",
        f"- сейчас в реестре: живо {alive}, умирает {dying}, умерло {dead} (всего {alive + dying + dead})",
        f"- результатов проверок за период: {checked}; проверок должно пройти сейчас: {due}",
    ]
    for item in transitions:
        arrow = f"{item.previous.value if item.previous is not None else '—'} → {item.current.value}"
        note = f" ({'; '.join(item.reasons)})" if item.reasons else ""
        findings.append(f"- переход {item.provider} …{item.mask}: {arrow}{note}")
    actions = [
        f"- помечено переходов состояний: {len(transitions)} (аудит append-only, ключи не изменялись)",
        f"- сигналов ротации resolver'у: {len(signals)} (мёртвые исключены из выдачи: resolver берёт только health=healthy без истёкшего срока)",
    ]
    proposals: list[str] = []
    if signals:
        proposals.append(
            "- доклейм вместо умерших: " + ", ".join(f"{item.provider} …{item.mask}" for item in signals) + " — цели для scout"
        )
    if due:
        proposals.append(f"- запустить план проверок живости: {due} ключей ждут доверенного исполнителя в изолированной среде")
    if not proposals:
        proposals.append("- хранилище в порядке, предложений нет")
    return "\n".join(
        [
            "# Ведомость хранилища ключей (vault-keeper)",
            "",
            f"Период: {period}",
            "",
            "## Что проверено",
            "- реестр добытых ключей: сроки (expires_at), здоровье по проверкам, квота, целостность секрета",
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


async def build_statement(
    session: AsyncSession,
    *,
    since: datetime,
    until: datetime | None = None,
    zone: str = DEFAULT_ZONE,
    actor_id: str = ACTOR,
) -> VaultStatement:
    """Ведомость за период: обход реестра (переходы + сигналы), затем счётчики и текст.

    Хранилище артефактов сюда не подключено: текст и счётчики возвращаются вызывающему
    (подключение `ArtifactStorage` — точка подключения в отчёте).
    """
    zone = _zone(zone)
    _require_actor(actor_id)
    since_utc = _aware(since)
    until_utc = await _now(session, until)
    if until_utc < since_utc:
        raise _validation_error("since")
    result = await sweep(session, zone=zone, at=until_utc, actor_id=actor_id)
    harvested = await session.scalar(
        select(func.count())
        .select_from(CredentialRow)
        .where(
            CredentialRow.zone == zone,
            CredentialRow.harvested_at.is_not(None),
            CredentialRow.harvested_at >= since_utc,
            CredentialRow.harvested_at <= until_utc,
        )
    )
    checked = await session.scalar(
        select(func.count())
        .select_from(CredentialCheckRow)
        .join(CredentialRow, CredentialRow.credential_id == CredentialCheckRow.credential_id)
        .where(
            CredentialRow.zone == zone,
            CredentialCheckRow.checked_at >= since_utc,
            CredentialCheckRow.checked_at <= until_utc,
        )
    )
    due = len(await due_checks(session, zone=zone, at=until_utc))
    alive = sum(1 for entry in result.entries if entry.state is VaultState.alive)
    dying = sum(1 for entry in result.entries if entry.state is VaultState.dying)
    dead = sum(1 for entry in result.entries if entry.state is VaultState.dead)
    period = f"{since_utc:%Y-%m-%d %H:%M}Z — {until_utc:%Y-%m-%d %H:%M}Z"
    text = format_statement(
        period,
        harvested=harvested or 0,
        checked=checked or 0,
        alive=alive,
        dying=dying,
        dead=dead,
        due=due,
        transitions=result.transitions,
        signals=result.signals,
    )
    return VaultStatement(
        period=period,
        text=text,
        harvested=harvested or 0,
        checked=checked or 0,
        alive=alive,
        dying=dying,
        dead=dead,
        due=due,
        transitions=result.transitions,
        signals=result.signals,
    )
