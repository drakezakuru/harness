"""TG-06: доставка уведомлений из outbox (потребитель `telegram`) в личный чат владельца.

В outbox лежит только «сущность изменилась» (C08), поэтому текст строится по актуальному состоянию сущности. Событие, за которым
уже есть более новая ревизия, не отправляется (новое уведомление придёт по более новому событию). Что не требует внимания
владельца, подтверждается без отправки. Доставка «минимум один раз»: после падения между отправкой и подтверждением возможен
повтор сообщения, но не повтор действия (кнопок в уведомлениях нет). Пауза системы доставку не останавливает: уведомление об
остановке должно дойти. Топики форум-группы появятся после решения владельца о составе группы (U15): пока всё идёт в личку."""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.bot.app import BotApp
from swarmdeck.bot.cards import claim_route_line, finding_text
from swarmdeck.bot.render import APPROVAL_KIND_RU, esc
from swarmdeck.bot.transport import TelegramApi, TelegramError
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task
from swarmdeck.core.models.credentials import SourceRow
from swarmdeck.core.models.outbox import OutboxDelivery
from swarmdeck.core.models.outbox import OutboxEvent as OutboxEventRow
from swarmdeck.services import (
    approvals,
    budget_admin,
    claim_route,
    credentials,
    findings,
    hermes_delivery,
    official_domains,
    outbox,
    owner_settings,
    preemption,
    reviews,
    system,
    tasks,
)
from swarmdeck.wire.c08_outbox import Consumer, OutboxClaim, OutboxEvent
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import parse_time

log = logging.getLogger("swarmdeck.bot.delivery")

BATCH = 25
BUDGET_CHECK_EVERY = 60.0
SWARM_ALERT_EVERY = 60.0
REJECT_DIGEST_EVERY = 24 * 3600.0
TELEGRAM_LIMIT = 4096
DIGEST_LIMIT = 3900  # лимит Telegram — 4096 знаков на сообщение
_SKIPPED = "skipped"
_STATE_RU = {"done": "готово", "failed": "не удалась", "cancelled": "отменена"}
_QUEUE_RU = {
    "paused": "система на паузе", "not_ready": "запуск задач ещё не разрешён", "network_not_ready": "сеть не готова",
    "resources": "не хватает памяти и процессов", "queue_order": "ожидает прохода очереди",
    "unsupported_role": "для роли задачи нет подключённого исполнителя",
}
_KIND_RU = APPROVAL_KIND_RU


@dataclass
class DeliveryReport:
    sent: int = 0
    skipped: int = 0
    failed: int = 0
    notes: list[str] = field(default_factory=list)


def _ascii_host(host: str) -> str | None:
    """Хост из отчёта — только в ASCII/punycode (омографы видны как есть), без IP-адресов; иначе не предлагается."""
    try:
        ascii_host = host.strip().lower().encode("idna").decode("ascii")
    except UnicodeError:
        return None
    if "." not in ascii_host or len(ascii_host) > 100 or re.fullmatch(r"[0-9.]+", ascii_host):
        return None
    return ascii_host


def _short(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[: limit - 1] + "…"


@dataclass(frozen=True)
class Rendered:
    text: str
    finding: dict[str, Any] | None = None  # карточка находки: к сообщению добавляются кнопки решения
    dedupe_key: str | None = None  # одинаковый ключ — одно сообщение (итог задачи приходит несколькими событиями одной ревизии)
    urgent: bool = False
    question: dict[str, Any] | None = None  # вопрос агента: к сообщению добавляются кнопки ответа
    approval: dict[str, Any] | None = None  # согласование: к сообщению добавляются «Разрешить/Запретить»
    official_new: tuple[str, ...] = ()  # хосты из принятого отчёта, которых нет в списке официальных: кнопки «считать официальным»


async def render(session: AsyncSession, event: OutboxEvent, *, owner_id: uuid.UUID) -> Rendered | None:
    """Уведомление или `None`, если сообщать нечего (устарело, не требует внимания, сущность исчезла)."""
    kind, entity_id, revision = event.entity_ref.type.value, uuid.UUID(event.entity_ref.id), int(event.entity_revision)
    try:
        if kind == "task":
            if event.event_type != "task.changed":
                return None  # task-scoped log.appended is not a result/state notification
            snapshot = await tasks.get_task_snapshot(session, entity_id)
            if revision < int(snapshot.revision):
                return None
            agent = f"{snapshot.agent_name} · " if snapshot.agent_name else ""
            head = f"<b>Задача</b> {esc(snapshot.task_id[:8])} · {esc(agent)}{esc(snapshot.role)}"
            state = snapshot.state.value
            if state in _STATE_RU:
                row = await session.get(Task, entity_id, populate_existing=True)
                if row is not None and (
                    row.role == "reviewer" or row.parent_id is not None  # подзадачи и ревью — внутренняя кухня: итог придёт в отчёте родителя
                    or (state != "done" and (row.params or {}).get("rework_of"))  # сорванную доработку закрывает исходный отчёт
                ):
                    return None
                # A terminal revision emits state_changed and finished. A delayed sibling must
                # not resend the result after worker restart; skipped/failed sends are not receipts.
                delivered = await session.scalar(
                    select(OutboxEventRow.event_id)
                    .join(OutboxDelivery, OutboxDelivery.event_id == OutboxEventRow.event_id)
                    .where(
                        OutboxEventRow.entity_type == "task",
                        OutboxEventRow.entity_id == entity_id,
                        OutboxEventRow.entity_revision == revision,
                        OutboxEventRow.event_type == "task.changed",
                        OutboxDelivery.consumer == Consumer.telegram.value,
                        OutboxDelivery.state == "delivered",
                        OutboxDelivery.remote_message_ref.like("%:%"),
                    )
                    .limit(1)
                )
                if delivered is not None:
                    return None
                result = await tasks.get_task_result(session, entity_id)
                summary = result.summary if result is not None else ""
                limit = 600
                banner = ""
                if state == "done":
                    decision = reviews.delivery_decision(row, summary) if row is not None else reviews.Delivery(True)
                    if not decision.send:
                        return None  # отчёт ждёт ревью, отправлен на доработку или отклонён: владельцу пока нечего читать
                    if decision.banner:
                        banner = f"\n<b>⚠ {esc(decision.banner)}</b>"
                    if reviews.MARKER in summary:
                        limit = 3000  # отчёт по шаблону содержит шаги и условия: 600 знаков их обрежут
                label = _STATE_RU[state]
                if state == "done" and str(getattr(snapshot, "result_outcome", "") or "").endswith("partial"):
                    label = "готово частично"
                for _ in range(8):  # экранирование раздувает текст: сообщение длиннее лимита Telegram не доставляется вовсе
                    tail = f"{banner}\n{esc(_short(summary, limit))}" if summary else banner
                    text = f"{head}: {label}.{tail}"
                    if len(text) <= DIGEST_LIMIT:
                        break
                    limit = max(200, int(limit * DIGEST_LIMIT / len(text) * 0.95))
                return Rendered(text, dedupe_key=f"task:{entity_id}:{revision}:{state}")
            if state == "queued":
                row = await session.get(Task, entity_id, populate_existing=True)
                if row is None or row.queue_alerted_at is None or row.queue_alerted_at < row.queued_at:
                    return None  # поставлена в очередь недавно: сообщать нечего
                reason = _QUEUE_RU.get(await preemption.queue_block_reason(session, task=row), "причина ожидания неизвестна")
                return Rendered(f"{head}: давно ждёт запуска — {reason}.")
            if state == "waiting" and snapshot.wait is not None and snapshot.wait.reason.value == "owner":
                question = await tasks.get_owner_question(session, entity_id)
                if question is None:
                    return None
                body = f"{head}: <b>агент спрашивает</b>\n{esc(_short(question['question'], 1500))}\n(ответить: кнопками ниже или в боте → Задачи → открыть задачу)"
                return Rendered(body, question={**question, "task_id": str(snapshot.task_id), "revision": int(snapshot.revision)},
                                dedupe_key=f"ask:{snapshot.task_id}:{question['question_id']}")
            return None
        if kind == "approval":
            approval = await approvals.get_approval(session, owner_id=owner_id, approval_id=entity_id)
            if revision < int(approval.revision) or approval.status.value != "pending":
                return None
            what = _KIND_RU.get(approval.action_kind.value, approval.action_kind.value)
            target = str(approval.target_ref.id)[:8]
            return Rendered(
                f"<b>Нужно ваше согласие:</b> {esc(what)} · <code>{esc(target)}</code>.\n"
                "Можно решить здесь или в панели → Согласования.",
                approval=approval.model_dump(mode="json"),
                dedupe_key=f"approval:{entity_id}:{revision}",
            )
        if kind == "finding":
            finding = await findings.get_finding(session, owner_id=owner_id, finding_id=entity_id)
            if revision < int(finding.revision) or finding.status.value != "new" or finding.favorite:
                return None
            decision, steps = await reviews.finding_delivery(session, entity_id)
            if not decision.send:
                return None  # отчёт задачи ждёт ревью (или отклонён): карточка придёт после вердикта
            card = finding.model_dump(mode="json")
            extra = ""
            if decision.banner:
                extra += f"\n<b>⚠ {esc(decision.banner)}</b>"
            if decision.reviewed:
                extra += "\n✔ Проверено ревьюером: да"
            else:
                extra += "\nПроверено ревьюером: нет"
            route = await claim_route.route_for(session, owner_id=owner_id, finding_id=entity_id)
            extra += "\n" + claim_route_line(route.route.value, route.reasons)
            if steps:
                extra += f"\n<b>Как получить:</b>\n{esc(_short(steps, 900))}"
            if decision.official:
                known = {d.lower() for d in await official_domains.list_domains(session)}
                new = [h for h in (_ascii_host(h) for h in decision.official) if h and h not in known][:3]
                if new:
                    extra += f"\nОфициальные сайты из отчёта: {esc(', '.join(new))} — нажмите кнопку ниже (или панель → Обходы), и условия с них станут «подтверждены»."
            return Rendered(finding_text(card) + extra + "\nРешить можно кнопками ниже или в панели → Находки.", card, official_new=tuple(new[:2]) if decision.official else ())
        if kind == "credential":
            key = await credentials.get_credential(session, entity_id)
            parts: list[str] = []
            urgent = False
            dead = list(await session.scalars(
                select(SourceRow.base_url).where(SourceRow.credential_id == entity_id, SourceRow.health == "dead", SourceRow.manual_enabled.is_(True)).order_by(SourceRow.base_url)
            ))
            if dead:
                names = ", ".join(esc(urlsplit(url).hostname or url) for url in dead)
                parts.append(f"<b>Ключ не принят провайдером:</b> {esc(key.provider)} …{esc(key.mask)} — источник {names} ответил отказом "
                             "(ключ неверен, отозван или закончился). Проверьте или замените ключ в панели → Ключи; пока источник не проверен заново, он не используется.")
                urgent = True
            if key.expires_at is not None:
                days = (parse_time(key.expires_at).date() - datetime.now(UTC).date()).days
                if 0 <= days <= 14:  # напоминания о сроке только в окне срока
                    when = "сегодня" if days == 0 else f"через {days} дн."
                    parts.append(f"<b>Ключ скоро истекает:</b> {esc(key.provider)} …{esc(key.mask)} — {when} Замените его в панели → Ключи.")
            return Rendered("\n".join(parts), urgent=urgent) if parts else None  # прочие изменения ключа владельца не беспокоят
        if kind == "system":
            control = await system.get_system_control(session)
            if revision < int(control.revision):
                return None
            if control.paused:
                return Rendered("<b>Система на паузе.</b>" + (f"\n{esc(_short(control.pause_reason, 200))}" if control.pause_reason else ""), urgent=True)
            return None  # снятие паузы — действие самого владельца; прочие изменения системы (готовность, контекст) не повод писать
    except SwarmError as exc:
        if exc.code is ErrorCode.not_found:
            return None
        raise
    return None


class DeliveryWorker:
    def __init__(
        self, sessionmaker: async_sessionmaker[AsyncSession], api: TelegramApi, *, chat_id: int, owner_id: uuid.UUID, app: BotApp | None = None
    ) -> None:
        self._sm, self._api, self._chat, self._owner, self._app = sessionmaker, api, chat_id, owner_id, app
        self._stop = asyncio.Event()
        self._sent_keys: dict[str, None] = {}
        self._budget_alerted: dict[str, str] = {}
        self._budget_checked: float | None = None
        self._reject_digest_at: float | None = None
        self._alerts_checked: float | None = None

    async def _budget_alerts(self) -> int:
        """Срочно, вне тихих часов: лимит расхода исчерпан или учёт заблокирован. Одно сообщение на наступление, пока состояние не сменится."""
        now = time.monotonic()
        if self._budget_checked is not None and now - self._budget_checked < BUDGET_CHECK_EVERY:
            return 0
        self._budget_checked = now
        async with transaction(self._sm) as session:
            view = await budget_admin.overview(session)
        hit = {
            s.policy.scope.value: s for s in view.scopes
            if s.policy.enabled and (s.blocked or (s.remaining_usd is not None and s.remaining_usd <= 0))
        }
        self._budget_alerted = {scope: state for scope, state in self._budget_alerted.items() if scope in hit}
        sent = 0
        for scope, view_scope in hit.items():
            state = "blocked" if view_scope.blocked else "exhausted"
            if self._budget_alerted.get(scope) == state:  # тот же исход уже сообщён; смена «исчерпан → заблокирован» — новое сообщение
                continue
            if view_scope.blocked:
                body = "учёт заблокирован: фактическая стоимость вызова превысила резерв. Платные вызовы остановлены; разберитесь в панели → Бюджет."
            else:
                body = (f"потрачено и зарезервировано {view_scope.total_usd} из {view_scope.policy.limit} USD. "
                        "Платные вызовы остановлены до сдвига окна или смены лимита в панели → Бюджет.")
            try:
                await self._api.send(self._chat, f"<b>Лимит расхода достигнут</b> ({esc(scope)}): {esc(body)}")
            except TelegramError as exc:
                log.warning("доставка: сообщение о лимите не отправлено (%s)", exc.code)
                continue
            self._budget_alerted[scope] = state
            sent += 1
        return sent

    async def _swarm_alerts(self, *, quiet: bool) -> int:
        """Тревоги роя (B8): карантин, очередь, зависание, цена ветки, сводки. В тихие часы ждут.

        L9: durable-обязательства — попытка ограничена, сбой виден как failed/backoff,
        повторная попытка помечается владельцу как возможный дубль."""
        now = time.monotonic()
        if quiet or (self._alerts_checked is not None and now - self._alerts_checked < SWARM_ALERT_EVERY):
            return 0
        self._alerts_checked = now
        async with transaction(self._sm) as session:
            claimed = await hermes_delivery.claim(session)
        sent = 0
        for index, item in enumerate(claimed):
            async with transaction(self._sm) as session:
                started = await hermes_delivery.prepare_send(session, item)
            if started is None:
                continue
            head = "<b>Рой (возможный повтор):</b> " if item.maybe_duplicate else "<b>Рой:</b> "
            try:
                async with asyncio.timeout(hermes_delivery.SEND_TIMEOUT_SECONDS):
                    await self._api.send(self._chat, head + esc(_short(item.text, 600)))
            except (TelegramError, TimeoutError) as exc:
                code, retry_after = (exc.code, exc.retry_after) if isinstance(exc, TelegramError) else ("timeout", None)
                if retry_after is not None and not 0 <= retry_after <= 2**31 - 1:
                    retry_after = None
                log.warning("доставка: тревога роя не отправлена (%s), попытка %s", code, item.attempt_no)
                async with transaction(self._sm) as session:
                    await hermes_delivery.mark_failed_attempt(
                        session, item.alert_id, error_code=code,
                        retry_after_seconds=retry_after, attempt_started_at=started,
                    )
                    if code == "rate_limited":
                        await hermes_delivery.release_unattempted(
                            session, claimed[index + 1:], error_code=code, retry_after_seconds=retry_after,
                        )
                if code == "rate_limited":
                    break  # флуд-контроль: остальные обязательства подождут следующего прохода
                continue
            async with transaction(self._sm) as session:
                await hermes_delivery.mark_delivered(session, item.alert_id, attempt_started_at=started)
            sent += 1
        return sent

    async def _reject_digest(self) -> int:
        """Раз в сутки: отчёты, которые ревьюер отклонил (по отдельности владельцу не уходят). Помечаются в БД — повтор после перезапуска не дублирует."""
        now = time.monotonic()
        if self._reject_digest_at is not None and now - self._reject_digest_at < REJECT_DIGEST_EVERY:
            return 0
        async with transaction(self._sm) as session:
            items = await reviews.rejected_digest(session)
        self._reject_digest_at = now
        if not items:
            return 0
        lines = [f"<b>Ревьюер отклонил отчётов: {len(items)}</b> (владельцу они не отправлялись)"]
        for task_id, goal, remarks in items:
            lines.append(f"• {esc(str(task_id)[:8])} — {esc(_short(goal, 80))}: {esc(_short('; '.join(remarks) or 'причины не указаны', 160))}")
        try:
            await self._api.send(self._chat, _short("\n".join(lines), DIGEST_LIMIT))
        except TelegramError as exc:
            log.warning("доставка: сводка отклонённого не отправлена (%s)", exc.code)
            self._reject_digest_at = None
            return 0
        async with transaction(self._sm) as session:
            await reviews.mark_digested(session, [task_id for task_id, _, _ in items])
        return 1

    async def _send_fitting(self, text: str, rows):
        """Сообщение длиннее лимита Telegram не доставляется вообще (400): такое уходит простым текстом без разметки, обрезанным."""
        if len(text) <= TELEGRAM_LIMIT:
            return await self._api.send(self._chat, text, rows)
        plain = html.unescape(re.sub(r"</?[a-z]+>", "", text))
        return await self._api.send(self._chat, plain[: TELEGRAM_LIMIT - 1] + "…", rows, plain=True)

    def _rows(self, rendered: Rendered):
        if rendered.approval is not None and self._app is not None:
            return self._app.approval_rows(self._chat, rendered.approval)
        card = rendered.finding
        if rendered.question is not None and self._app is not None:
            q = rendered.question
            return self._app.question_rows(self._chat, uuid.UUID(q["task_id"]), int(q["revision"]), q)
        if card is None or self._app is None:
            return None
        rows = self._app.finding_rows(
            self._chat, uuid.UUID(card["finding_id"]), int(card["revision"]), status=card["status"], favorite=bool(card["favorite"])
        )
        return [*rows, *self._app.official_rows(self._chat, list(rendered.official_new))] if rendered.official_new else rows

    async def _finish(self, claim: OutboxClaim, *, ref: str | None) -> None:
        async with transaction(self._sm) as session:
            await outbox.ack(session, claim, remote_message_ref=ref)

    async def _defer(self, claim: OutboxClaim, *, when: datetime, reason: str) -> None:
        async with transaction(self._sm) as session:
            await outbox.defer(session, claim, available_at=when, reason=reason)

    @staticmethod
    def _quiet_end(now: datetime, minute: int) -> datetime:
        delta = (minute - (now.hour * 60 + now.minute)) % 1440
        return now.replace(second=0, microsecond=0) + timedelta(minutes=delta or 1440)

    @staticmethod
    def _next_digest(now: datetime) -> datetime:
        epoch = int(now.timestamp())
        return datetime.fromtimestamp((epoch // 900 + 1) * 900, UTC)

    @staticmethod
    def _quiet(settings, now: datetime) -> bool:
        start, end = settings.quiet_start_utc_minute, settings.quiet_end_utc_minute
        if start is None or end is None or start == end:
            return False
        minute = now.hour * 60 + now.minute
        return start <= minute < end if start < end else minute >= start or minute < end

    async def _send_digest(self, items: list[tuple[OutboxClaim, Rendered]]) -> tuple[int, int]:
        """Один дайджест из пачки: повторы (в том числе внутри пачки) пропускаются; что не влезло в сообщение — переносится в следующий
        дайджест, а не считается доставленным. Возвращает (отправлено, не отправлено сейчас без ошибки)."""
        seen: set[str] = set()
        unique: list[tuple[OutboxClaim, Rendered]] = []
        dropped = 0
        for claim, rendered in items:
            key = rendered.dedupe_key
            if key is not None and (key in self._sent_keys or key in seen):
                await self._finish(claim, ref=_SKIPPED)
                dropped += 1
                continue
            if key is not None:
                seen.add(key)
            unique.append((claim, rendered))
        if not unique:
            return 0, dropped
        lines = ["<b>Дайджест уведомлений</b>"]
        size = len(lines[0])
        included: list[tuple[OutboxClaim, Rendered]] = []
        overflow: list[OutboxClaim] = []
        for claim, rendered in unique:
            line = "• " + esc(_short(rendered.text, 240))
            if included and size + 1 + len(line) > DIGEST_LIMIT:
                overflow.append(claim)
                continue
            lines.append(line)
            size += 1 + len(line)
            included.append((claim, rendered))
        try:
            message_id = await self._api.send(self._chat, "\n".join(lines))
        except TelegramError as exc:
            log.warning("дайджест: %s уведомлений не отправлено (%s)", len(unique), exc.code)
            for claim, _ in unique:
                await self._retry(claim, exc)
            return 0, dropped
        ref = f"{self._chat}:{message_id}" if message_id is not None else None
        for claim, rendered in included:
            if rendered.dedupe_key is not None:
                self._sent_keys[rendered.dedupe_key] = None
            await self._finish(claim, ref=ref)
        for claim in overflow:
            await self._defer(claim, when=self._next_digest(datetime.now(UTC)), reason="digest_wait")
        while len(self._sent_keys) > 500:
            self._sent_keys.pop(next(iter(self._sent_keys)))
        return len(included), dropped + len(overflow)

    async def _retry(self, claim: OutboxClaim, error: TelegramError) -> None:
        code = ErrorCode.rate_limited if error.code == "rate_limited" else ErrorCode.dependency_unavailable
        async with transaction(self._sm) as session:
            await outbox.fail(session, claim, error_code=code, retry_after_seconds=int(error.retry_after) if error.retry_after else None)

    async def tick(self) -> DeliveryReport:
        report = DeliveryReport()
        async with transaction(self._sm) as session:
            claims = await outbox.claim(session, Consumer.telegram, limit=BATCH)
        async with transaction(self._sm) as session:
            settings = await owner_settings.get_notifications(session)
        now = datetime.now(UTC)
        quiet = self._quiet(settings, now)
        digest_items: list[tuple[OutboxClaim, Rendered]] = []
        for claim in claims:
            try:
                async with transaction(self._sm) as session:
                    rendered = await render(session, claim.event, owner_id=self._owner)
            except Exception as exc:  # noqa: BLE001 — одно событие не должно блокировать остальные; неотправленное вернётся по backoff
                log.warning("доставка: событие %s не разобрано (%s)", claim.event.event_id, type(exc).__name__)
                async with transaction(self._sm) as session:
                    await outbox.fail(session, claim, error_code=ErrorCode.dependency_unavailable)
                report.failed += 1
                continue
            if rendered is None:
                await self._finish(claim, ref=_SKIPPED)
                report.skipped += 1
                continue
            if rendered.dedupe_key is not None and rendered.dedupe_key in self._sent_keys:
                await self._finish(claim, ref=_SKIPPED)
                report.skipped += 1
                continue
            if not rendered.urgent:
                async with transaction(self._sm) as session:
                    deferred = await outbox.deferred_reason(session, claim)
                if quiet:
                    await self._defer(claim, when=self._quiet_end(now, settings.quiet_end_utc_minute), reason="quiet_hours")
                    report.skipped += 1
                    continue
                if deferred == "quiet_hours" or (settings.digest_enabled and deferred == "digest_wait"):
                    digest_items.append((claim, rendered))
                    continue
                if settings.digest_enabled:
                    await self._defer(claim, when=self._next_digest(now), reason="digest_wait")
                    report.skipped += 1
                    continue
            try:
                message_id = await self._send_fitting(rendered.text, self._rows(rendered))
            except TelegramError as exc:
                log.warning("доставка: событие %s не отправлено (%s)", claim.event.event_id, exc.code)
                await self._retry(claim, exc)
                report.failed += 1
                continue
            if rendered.dedupe_key is not None:
                self._sent_keys[rendered.dedupe_key] = None
                while len(self._sent_keys) > 500:
                    self._sent_keys.pop(next(iter(self._sent_keys)))
            await self._finish(claim, ref=f"{self._chat}:{message_id}" if message_id is not None else None)
            report.sent += 1
        try:
            report.sent += await self._budget_alerts()
        except Exception as exc:  # noqa: BLE001 — сбой проверки лимита не мешает доставке остального
            log.warning("доставка: проверка лимита расхода не удалась (%s)", type(exc).__name__)
        try:
            report.sent += await self._swarm_alerts(quiet=quiet)
        except Exception as exc:  # noqa: BLE001 — тревоги роя не мешают основной доставке
            log.warning("доставка: тревоги роя не удались (%s)", type(exc).__name__)
        if not quiet:
            try:
                report.sent += await self._reject_digest()
            except Exception as exc:  # noqa: BLE001 — сводка не мешает основной доставке
                log.warning("доставка: сводка отклонённого не удалась (%s)", type(exc).__name__)
        if digest_items:
            sent, skipped = await self._send_digest(digest_items)
            report.sent += sent
            report.skipped += skipped
            report.failed += len(digest_items) - sent - skipped
        return report

    async def run(self, interval: float = 2.0) -> None:
        log.info("доставка уведомлений запущена")
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception as exc:  # noqa: BLE001 — цикл не умирает молча; значения в лог не идут
                log.error("доставка: проход упал (%s)", type(exc).__name__)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), interval)

    def stop(self) -> None:
        self._stop.set()
