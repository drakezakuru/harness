"""Обработчики согласованных jobs планировщика (реестр имён — `dontdo/guards/scheduler.py`) и их расписания по умолчанию.

Здесь только jobs, у которых уже есть что исполнять. Остальные согласованные (обход источников, бэкап, ретеншн, суточный
отчёт, rollup) подключают свои домены через `JobSpec`. Расписания — в UTC: часовой пояс владельца не задан (предложено;
меняется правкой расписания job'а)."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.gateway.safe_fetch import SystemResolver
from swarmdeck.ops.backup import (
    ARCHIVE_PREFIX,
    ARCHIVE_SUFFIX,
    PgTarget,
    create_backup,
    prune_backups,
)
from swarmdeck.ops.restore_check import check_restore
from swarmdeck.roy_control import queue as roy_queue
from swarmdeck.services import (
    approvals,
    budget_guard,
    claim_pipeline,
    contenter,
    credentials,
    documentalist,
    events,
    feed,
    feed_readers,
    feeds,
    finding_search,
    finding_workspace,
    findings,
    outbox,
    owner_sessions,
    pool_keeper,
    post_angle,
    postman,
    profiles,
    quarantine,
    scheduler,
    scout,
    swarm_ops,
    tasks,
    vault_keeper,
    waits_responder,
)
from swarmdeck.services import (
    frames as frames_service,
)
from swarmdeck.services.jobspecs import JobContext, discover_specs
from swarmdeck.services.jobspecs import schedules as module_schedules
from swarmdeck.services.scheduler import JobSpec, JobView
from swarmdeck.services.selfreview import job_spec_handler
from swarmdeck.wire.c08_outbox import EntityType, EventType
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import rev_to_int

log = logging.getLogger("swarmdeck.jobs")


@dataclass(frozen=True)
class BackupConfig:
    target: PgTarget
    directory: Path
    artifact_root: Path | None = None


@dataclass(frozen=True)
class RetentionConfig:
    """Сессии под отдельной ролью `swarmdeck_retention`: только она вправе удалять (DB-01); у runtime DELETE на эти таблицы нет."""

    sessionmaker: async_sessionmaker[AsyncSession]


@dataclass(frozen=True)
class RestoreTestConfig:
    """Роль с правом создавать БД (CREATEDB) и каталог бэкапов: еженедельная проверка, что последний архив реально восстанавливается."""

    admin: PgTarget
    directory: Path


class RestoreCheckFailed(Exception):
    """Восстановление не прошло или числа строк разошлись (подробности — в журнале процесса, в записи job — только тип)."""


RETENTION_BATCH = 500
RETENTION_MAX_BATCHES = 40  # потолок за один запуск: хвост доедается следующими сутками, а не одной долгой транзакцией

DEFAULT_SCHEDULES: dict[str, dict[str, Any]] = {
    "retention": {"kind": "cron", "timezone": "UTC", "expression": "15 5 * * *"},
    "restore_test": {"kind": "cron", "timezone": "UTC", "expression": "45 4 * * 0"},
    "feeds_sweep": {"kind": "cron", "timezone": "UTC", "expression": "20 */6 * * *"},  # job создаётся выключенным: включает владелец
    "key_expiry_reminder": {"kind": "cron", "timezone": "UTC", "expression": "0 9 * * *"},
    "backup": {"kind": "cron", "timezone": "UTC", "expression": "30 4 * * *"},
    "swarm_alerts": {"kind": "cron", "timezone": "UTC", "expression": "*/5 * * * *"},
    "swarm_daily": {"kind": "cron", "timezone": "UTC", "expression": "0 7 * * *"},
    "weekly_review": {"kind": "cron", "timezone": "UTC", "expression": "0 6 * * 1"},
    "selfreview": {"kind": "cron", "timezone": "UTC", "expression": "20 6 * * 1"},
    "findings_followup": {"kind": "cron", "timezone": "UTC", "expression": "10 */3 * * *"},
    # Поиск НОВЫХ находок (посты Telegram + Parallel Search, резерв — SearXNG). До 2026-10-20 такой
    # джобы не было вовсе: `findings_followup` заводит проверки только на уже существующие находки.
    "findings_search": {"kind": "cron", "timezone": "UTC", "expression": "0 */6 * * *"},
    "waits_followup": {"kind": "cron", "timezone": "UTC", "expression": "*/5 * * * *"},  # автоответ на типовые блокеры агентов
    "findings_workspace_sync": {"kind": "cron", "timezone": "UTC", "expression": "*/10 * * * *"},  # папки находок
    "jailbreak_scout": {"kind": "cron", "timezone": "UTC", "expression": "30 5 * * 1"},
    "quarantine_sweep": {"kind": "cron", "timezone": "UTC", "expression": "*/10 * * * *"},
    "roy_requeue": {"kind": "cron", "timezone": "UTC", "expression": "* * * * *"},
    "proxy_probe": {"kind": "cron", "timezone": "UTC", "expression": "*/15 * * * *"},
    "competitor_angle": {"kind": "cron", "timezone": "UTC", "expression": "40 */4 * * *"},
    "budget_guard": {"kind": "cron", "timezone": "UTC", "expression": "*/15 * * * *"},
    "budget_weekly": {"kind": "cron", "timezone": "UTC", "expression": "30 6 * * 1"},
    "postman_waiting_list": {"kind": "cron", "timezone": "UTC", "expression": "0 9 * * *"},
    "postman_night_digest": {"kind": "cron", "timezone": "UTC", "expression": "0 22 * * *"},
    # Новые роли (архитектура РОЛИ-2026-10-17, ПЛАН-РОЯ-2026-10-17 «Фиксы надзора»). Обработчики
    # появляются в build_registry по мере сборки сервисов; расписание без обработчика инертно
    # (ensure_default_jobs создаёт jobs только для имён из реестра).
    "vault_keeper": {"kind": "cron", "timezone": "UTC", "expression": "10 */6 * * *"},  # проверки живости ключей, 6 ч
    "backup_keeper_weekly": {"kind": "cron", "timezone": "UTC", "expression": "25 5 * * 0"},  # пульс таймеров + RPO
    "backup_keeper_monthly": {"kind": "cron", "timezone": "UTC", "expression": "55 5 1 * *"},  # проверка восстановления, RTO-замер
    "librarian_daily": {"kind": "cron", "timezone": "UTC", "expression": "40 5 * * *"},  # свёртка памяти роя, сутки
    "sentinel_sweep": {"kind": "cron", "timezone": "UTC", "expression": "35 */6 * * *"},  # гигиена, 6 ч
    "ramzes_keeper_daily": {"kind": "cron", "timezone": "UTC", "expression": "20 6 * * *"},  # журнал отказов, сутки
    "ramzes_keeper_weekly": {"kind": "cron", "timezone": "UTC", "expression": "20 7 * * 1"},  # охота/бенчмарки, неделя
    "harness_keeper": {"kind": "cron", "timezone": "UTC", "expression": "5 3 * * *"},  # стенд тестов, ночь
    # Волна 7: новые роли (pool-keeper, documentalist, contenter)
    "pool_keeper_forecast": {"kind": "cron", "timezone": "UTC", "expression": "0 */6 * * *"},  # прогноз расходников
    "documentalist_drift": {"kind": "cron", "timezone": "UTC", "expression": "0 3 * * *"},  # дрейф доков
    "contenter_queue": {"kind": "cron", "timezone": "UTC", "expression": "30 */4 * * *"},  # черновики постов
}


def all_schedules() -> dict[str, dict[str, Any]]:
    """Расписания по умолчанию: встроенные + из модулей `jobspecs/` (модуль перекрывает встроенное)."""
    return {**DEFAULT_SCHEDULES, **module_schedules()}


def build_registry(
    sessionmaker: async_sessionmaker[AsyncSession], owner_id: uuid.UUID | None = None, *,
    backup: BackupConfig | None = None, retention: RetentionConfig | None = None, restore_test: RestoreTestConfig | None = None,
    conductor_chat: Any = None, swarm: bool = False,
) -> Mapping[str, JobSpec]:
    async def key_expiry_reminder(job: JobView, due: datetime) -> str:
        """За 14/7/1 день до срока ключа — уведомление владельцу. Только локальные данные, сети нет."""
        async with transaction(sessionmaker) as session:
            warnings = await credentials.expiration_warnings(session, at=due)
            for warning in warnings:
                key = await credentials.get_credential(session, warning.credential_id)
                await events.emit(
                    session,
                    events.DomainEvent(
                        event_type=EventType.credential_changed.value, entity_type=EntityType.credential.value,
                        entity_id=warning.credential_id, entity_revision=rev_to_int(key.revision), correlation_id=uuid.uuid4(),
                        payload={"invalidate": True, "reason": "changed"}, consumers=("telegram",),
                    ),
                )
        return f"напоминаний: {len(warnings)}"

    async def source_sweep(job: JobView, due: datetime) -> str:
        """Суточный обход по профилю: обычная задача искателя с закреплённой ревизией профиля. Допуск, бюджет, СТОП и сеть —
        на запуске задачи, как у любой другой."""
        assert owner_id is not None and job.subject is not None
        async with transaction(sessionmaker) as session:
            profile = await profiles.get_profile(session, job.subject)
            if not profile.enabled:
                return "профиль выключен"
            task = await tasks.create_task(
                session, goal=profiles.sweep_goal(profile), created_by=owner_id, role="finder", params=profiles.pin(profile)
            )
        return f"задача {task.task_id}"

    async def feeds_sweep(job: JobView, due: datetime) -> str:
        """Обход включённых rss/web/reddit-источников: по хосту с паузой, не чаще раза в час на источник, до 50 за запуск."""
        totals = await feeds.sweep(sessionmaker, fetch=feed_readers.make_fetcher(SystemResolver()))
        return f"источников: {totals['feeds']}, новых записей: {totals['new_items']}, сбоев: {totals['failed']}"

    async def quarantine_sweep(job: JobView, due: datetime) -> str:
        """Задачи, упавшие 3 раза подряд, — в карантин; Главный предлагает новый план (запуск — только решением владельца)."""
        assert owner_id is not None
        async with transaction(sessionmaker) as session:
            totals = await quarantine.sweep(session, conductor_chat, owner_id)
        return f"в карантин: {totals['quarantined']}, планов: {totals['replanned']}"

    async def swarm_alerts(job: JobView, due: datetime) -> str:
        """Заводит тревоги роя (карантин, очередь > 30 мин, зависание, цена ветки); рассылает бот."""
        async with transaction(sessionmaker) as session:
            return f"новых тревог: {await swarm_ops.collect_alerts(session)}"

    async def swarm_daily(job: JobView, due: datetime) -> str:
        async with transaction(sessionmaker) as session:
            return f"сводок: {await swarm_ops.daily_extras(session)}"

    async def weekly_review(job: JobView, due: datetime) -> str:
        async with transaction(sessionmaker) as session:
            return "готово" if await swarm_ops.weekly_review(session) else "уже есть"

    async def findings_followup(job: JobView, due: datetime) -> str:
        assert owner_id is not None
        async with transaction(sessionmaker) as session:
            n_tasks = await swarm_ops.followup_findings(session, owner_id)
            claims = await claim_pipeline.auto_claim_sweep(session, owner_id, limit=2)
        return f"задач по находкам: {n_tasks}, авто-claim: {claims['started']}"

    async def findings_search(job: JobView, due: datetime) -> str:
        """Новые находки из постов Telegram и поиска. Сеть и деньги — внутри сервиса: допуск, резерв, расчёт."""
        assert owner_id is not None
        stats = await finding_search.sweep(sessionmaker, owner_id, now=due)
        return finding_search.format_stats(stats)

    async def waits_followup(job: JobView, due: datetime) -> str:
        """Типовые блокеры агентов (браузер, неизвестный исход) закрываются без владельца; деньги и аккаунты — ему.

        Здесь же фиксируются истёкшие approvals: их статус и так считается истёкшим при чтении, но строки
        должны перейти в `expired`, иначе список одобрений и аудит показывают живое одобрение."""
        async with transaction(sessionmaker) as session:
            stats = await waits_responder.sweep(session, now=due)
            expired = await approvals.expire_due(session, at=due)
        return (
            f"проверено: {stats['checked']}, отвечено: {stats['answered']} "
            f"(повтор: {stats['restarted']}, partial: {stats['partial']}), владельцу: {stats['skipped']}, "
            f"истекло одобрений: {expired}"
        )

    async def findings_workspace_sync(job: JobView, due: datetime) -> str:
        """Материализовать папку на каждую находку: оффер, доказательства, попытки, задачи, вопросы агентов."""
        async with transaction(sessionmaker) as session:
            stats = await finding_workspace.sync_all(session)
        if not stats["enabled"]:
            return "папки выключены (нет SWARMDECK_FINDINGS_DIR/SWARMDECK_ARTIFACT_DIR)"
        return f"карточек: {stats['written']}, сбоев: {stats['failed']}"

    async def proxy_probe(job: JobView, due: datetime) -> str:
        async with transaction(sessionmaker) as session:
            res = await claim_pipeline.probe_proxies(session)
        return f"проверено прокси: {res['checked']}, живых: {res['ok']}, мёртвых: {res['dead']}"

    async def competitor_angle(job: JobView, due: datetime) -> str:
        assert owner_id is not None
        async with transaction(sessionmaker) as session:
            res = await post_angle.sweep_competitor_angles(session, owner_id, chat=conductor_chat, limit=3)
        return f"просмотрено записей: {res['seen']}, черновиков угла: {res['created']}"

    async def jailbreak_scout(job: JobView, due: datetime) -> str:
        """Раз в неделю: новые jailbreak-репозитории GitHub → кандидаты (подключает только владелец вручную)."""
        fetch = feed_readers.make_fetcher(SystemResolver())
        async with transaction(sessionmaker) as session:
            totals = await scout.run_scout(session, fetch)
        return f"просмотрено: {totals['seen']}, новых кандидатов: {totals['added']}, сбоев: {totals['failed']}"

    async def daily_backup(job: JobView, due: datetime) -> str:
        """Локальный бэкап: согласованный дамп, проверка архива, затем политика хранения владельца (48 ч все, старше — по одной в сутки, 30 дней)."""
        assert backup is not None
        result = await asyncio.to_thread(create_backup, backup.target, backup.directory, keep=None, artifact_root=backup.artifact_root)
        removed = await asyncio.to_thread(prune_backups, backup.directory)
        return f"бэкап {result.path.name}, удалено старых: {len(removed)}"

    async def daily_retention(job: JobView, due: datetime) -> str:
        """Срок хранения по решению владельца: доставленная лента и исходящие — 30 дней; обычные карточки — 30 дней, избранное,
        решения, ревизии и доказательства избранного остаются. Пачками, каждая в своей транзакции под ролью retention."""
        assert retention is not None

        async def drain(purge) -> int:
            total = 0
            for _ in range(RETENTION_MAX_BATCHES):
                async with transaction(retention.sessionmaker) as session:
                    deleted = await purge(session)
                total += deleted
                if deleted < RETENTION_BATCH:
                    break
            return total

        frames_deleted = 0

        async def purge_frames(session) -> int:
            nonlocal frames_deleted
            n = await frames_service.purge_old(session, limit=RETENTION_BATCH)
            frames_deleted += n
            return n

        evidence = 0

        async def purge_cards(session) -> int:
            nonlocal evidence
            report = await findings.purge_expired(session, limit=RETENTION_BATCH)
            evidence += report.evidence
            return report.findings

        feed_rows = await drain(lambda s: feed.purge_old_feed(s, limit=RETENTION_BATCH))
        outbox_rows = await drain(lambda s: outbox.purge_delivered(s, limit=RETENTION_BATCH))
        cards = await drain(purge_cards)
        auth_rows = await drain(lambda s: owner_sessions.purge_auth_history(s, limit=RETENTION_BATCH))
        await drain(purge_frames)
        return f"лента: {feed_rows}, исходящие: {outbox_rows}, карточки: {cards}, доказательства: {evidence}, вход: {auth_rows}, кадры: {frames_deleted}"

    async def weekly_restore_test(job: JobView, due: datetime) -> str:
        """Раз в неделю: новейший архив → временная БД → сверка строк → БД удалена. Расхождение или отказ — сбой job'а."""
        assert restore_test is not None
        archives = sorted(
            (p for p in restore_test.directory.iterdir() if p.name.startswith(ARCHIVE_PREFIX) and p.name.endswith(ARCHIVE_SUFFIX) and p.is_file() and not p.is_symlink()),
            key=lambda p: p.name,
        )
        if not archives:
            raise RestoreCheckFailed("нет ни одного бэкапа")
        newest = archives[-1]
        result = await asyncio.to_thread(check_restore, newest, admin=restore_test.admin, new_db=f"swd_restore_test_{uuid.uuid4().hex[:12]}")
        if not result.ok:
            log.error("проверка восстановления %s: %s %s", newest.name, result.note or "", "; ".join(result.mismatches))
            raise RestoreCheckFailed(newest.name)
        return f"архив {newest.name}: таблиц {result.tables}, расхождений 0" + (f" ({result.note})" if result.note else "")

    async def budget_guard_sweep(job: JobView, due: datetime) -> str:
        """Сторож бюджета (15 мин): расход против квот; превышение → стоп роевых задач + алерт."""
        async with transaction(sessionmaker) as session:
            outcome = await budget_guard.run_guard(session, now=due)
        return f"квот нарушено: {len(outcome.breaches)}, стоп: {outcome.stop_active}"

    async def postman_waiting_list(job: JobView, due: datetime) -> str:
        """Ежедневный список «ждёт владельца» одним сообщением с кнопками."""
        async with transaction(sessionmaker) as session:
            res = await postman.enqueue_waiting_list(session, at=due)
        return "список поставлен" if res.accepted else "ждущих нет"

    async def postman_night_digest(job: JobView, due: datetime) -> str:
        """Ночной дайджест дня одним сообщением."""
        async with transaction(sessionmaker) as session:
            res = await postman.enqueue_night_digest(session, day=due.date(), at=due)
        return "дайджест поставлен" if res.accepted else "уже был"

    async def vault_keeper_sweep(job: JobView, due: datetime) -> str:
        """Хранитель добытых ключей (6 ч): перевывод состояний реестра, пометка переходов аудитом,
        сигнал ротации на смерть ключа. Сами проверки живости делает доверенный исполнитель в
        изолированной среде; здесь — только реестр (masked, значений ключей нет)."""
        async with transaction(sessionmaker) as session:
            result = await vault_keeper.sweep(session, at=due)
        return f"ключей: {len(result.entries)}, переходов: {len(result.transitions)}, сигналов ротации: {len(result.signals)}"

    async def pool_keeper_forecast(job: JobView, due: datetime) -> str:
        """Прогноз расходников: когда кончатся почта/карты/прокси (алерт через почтальона)."""
        async with transaction(sessionmaker) as session:
            res = await pool_keeper.sweep(session, now=due)
        return f"прогнозов: {res}"

    async def documentalist_drift(job: JobView, due: datetime) -> str:
        """Дрейф документации: битые ссылки и несуществующие команды в docs/."""
        report = await asyncio.to_thread(documentalist.scan_repo)
        return f"проблем: {len(getattr(report, 'issues', []) or [])}"

    async def contenter_queue(job: JobView, due: datetime) -> str:
        """Черновики постов из одобренных находок (гейты sentinel+reviewer внутри)."""
        assert owner_id is not None
        async with transaction(sessionmaker) as session:
            res = await contenter.sweep_approved(session, owner_id, limit=3)
        return f"черновиков: {res.get('created', 0)}"

    async def roy_requeue(job: JobView, due: datetime) -> str:
        """Вернуть задачи роя без пульса; один retry, затем failed."""
        async with transaction(sessionmaker) as session:
            report = await roy_queue.reap_stale(session)
        return f"roy requeue: {len(report)}"

    registry = {"key_expiry_reminder": JobSpec(key_expiry_reminder)}
    if restore_test is not None:
        registry["restore_test"] = JobSpec(weekly_restore_test)
    if retention is not None:
        registry["retention"] = JobSpec(daily_retention)
    if backup is not None:
        registry["backup"] = JobSpec(daily_backup)
    if owner_id is not None and conductor_chat is not None:
        registry["quarantine_sweep"] = JobSpec(quarantine_sweep)
    if swarm:  # тревоги и сводки роя; разведчик — тоже только в рабочем процессе
        registry["jailbreak_scout"] = JobSpec(jailbreak_scout, needs_network=True)
    if swarm:  # тревоги и сводки роя: включаются только в рабочем процессе, не в минимальном реестре
        registry["swarm_alerts"] = JobSpec(swarm_alerts)
        registry["swarm_daily"] = JobSpec(swarm_daily)
        registry["weekly_review"] = JobSpec(weekly_review)
        registry["selfreview"] = JobSpec(job_spec_handler(sessionmaker, owner_id=owner_id))
        if owner_id is not None:
            registry["findings_followup"] = JobSpec(findings_followup)
            registry["findings_search"] = JobSpec(findings_search, needs_network=True)
            registry["waits_followup"] = JobSpec(waits_followup)
            registry["findings_workspace_sync"] = JobSpec(findings_workspace_sync)
            registry["competitor_angle"] = JobSpec(competitor_angle)
        registry["proxy_probe"] = JobSpec(proxy_probe, needs_network=True)
        registry["budget_guard"] = JobSpec(budget_guard_sweep)
        registry["budget_weekly"] = JobSpec(budget_guard_sweep)
        registry["postman_waiting_list"] = JobSpec(postman_waiting_list)
        registry["postman_night_digest"] = JobSpec(postman_night_digest)
        registry["pool_keeper_forecast"] = JobSpec(pool_keeper_forecast)
        registry["documentalist_drift"] = JobSpec(documentalist_drift)
        registry["contenter_queue"] = JobSpec(contenter_queue)
        registry["vault_keeper"] = JobSpec(vault_keeper_sweep)
        registry["roy_requeue"] = JobSpec(roy_requeue)
    if owner_id is not None:
        registry["feeds_sweep"] = JobSpec(feeds_sweep, needs_network=True)
        registry["source_sweep"] = JobSpec(source_sweep, needs_network=True)  # без готовности сети обход не плодит задачи, которым нечем идти в сеть
    # Модульные jobs: новый файл в `services/jobspecs/` подключается сам, без правки этого списка.
    # Совпадающее имя перекрывает встроенный обработчик — так модуль можно вынести постепенно.
    registry.update(discover_specs(JobContext(
        sessionmaker=sessionmaker, owner_id=owner_id, conductor_chat=conductor_chat,
        backup=backup, retention=retention, restore_test=restore_test, swarm=swarm,
    )))
    return registry


async def ensure_default_jobs(session: AsyncSession, registry: Mapping[str, JobSpec]) -> list[str]:
    """Создаёт недостающие согласованные jobs (только те, у которых есть обработчик) с расписанием по умолчанию; существующие
    и правки владельца не трогает."""
    created: list[str] = []
    for name in registry:
        schedule = all_schedules().get(name)
        if schedule is None:
            continue
        try:
            async with session.begin_nested():
                await scheduler.create_job(session, name=name, schedule=schedule)
            created.append(name)
        except SwarmError as exc:
            if exc.code is not ErrorCode.state_conflict:
                raise
    return created
