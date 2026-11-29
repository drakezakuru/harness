"""«Что осталось настроить»: чек-лист первого запуска для владельца. Только чтение; ничего не включает и не подбирает."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.core import SystemControl
from swarmdeck.core.models.credentials import CredentialRow, SourceRow
from swarmdeck.core.models.official_domains import OfficialDomainRow
from swarmdeck.core.models.profiles import SearchProfileRow
from swarmdeck.core.models.source_models import SourceModelRow
from swarmdeck.services import readiness


@dataclass(frozen=True)
class SetupItem:
    key: str
    title: str
    done: bool
    hint: str
    where: str


async def _count(session: AsyncSession, query) -> int:
    return int(await session.scalar(query) or 0)


async def get_setup(session: AsyncSession, *, search_configured: bool) -> list[SetupItem]:
    keys = await _count(session, select(func.count()).select_from(CredentialRow).where(CredentialRow.manual_enabled.is_(True)))
    sources = await _count(
        session,
        select(func.count(func.distinct(SourceRow.source_id)))
        .select_from(SourceRow)
        .join(SourceModelRow, SourceModelRow.source_id == SourceRow.source_id)
        .where(SourceRow.manual_enabled.is_(True), SourceModelRow.enabled.is_(True)),
    )
    live = await _count(
        session, select(func.count()).select_from(SourceRow).where(SourceRow.manual_enabled.is_(True), SourceRow.health == "healthy")
    )
    domains = await _count(session, select(func.count()).select_from(OfficialDomainRow))
    profiles = await _count(session, select(func.count()).select_from(SearchProfileRow).where(SearchProfileRow.enabled.is_(True)))
    control = await session.get(SystemControl, 1)
    ready = control is not None and control.dispatch_ready and (await readiness.evaluate(session)).valid
    return [
        SetupItem("ready", "Запуск задач разрешён (готовность сети)", ready, "Пока нет готовности, задачи стоят в очереди. Её даёт служба hostctl либо режим SWARMDECK_LOCAL_HOST=1 (только исследователь и искатель, без песочниц).", ""),
        SetupItem("key", "Ключ провайдера подключён и включён", keys > 0, "Без ключа помощникам нечем думать. Бесплатные модели — по вашему выбору.", "/keys"),
        SetupItem("model", "У источника включена модель", sources > 0, "Источник без включённой модели не получит ни одного вызова.", "/keys"),
        SetupItem("live", "Связь с источником проверена", live > 0, "Нажмите «Проверить связь»: пока не проверено, статус честно «не проверен».", "/keys"),
        SetupItem("search", "Поиск подключён", search_configured, "Нужен ваш SearXNG (SWARMDECK_SEARCH_URL при запуске сервера, не в панели). Без него помощники не ищут по интернету.", ""),
        SetupItem("official", "Указаны официальные сайты сервисов", domains > 0, "Пока список пуст, условия ни одной находки не будут «подтверждены».", "/profiles"),
        SetupItem("profile", "Есть включённый профиль обхода", profiles > 0, "Профиль говорит, что искать каждый день.", "/profiles"),
    ]
