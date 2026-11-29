"""Обработчики доменов отката C21 внутри процесса: `prompts` (версии промптов) и `config` (официальные домены).

Откат — новая версия/строка, а не стирание истории. Что откатить нельзя (цель промпта, созданная после точки, не
исчезает — история append-only), возвращается как `reverted=False` с причиной: квитанция честно скажет `partial`.
`db_rows`, `db_schema`, `release_image` обработчиков не имеют и в квитанции остаются `handler_unavailable`.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.prompts import PromptPointerRow
from swarmdeck.services import official_domains, profiles, prompts
from swarmdeck.services.rollback import (
    DOMAIN_HANDLERS,
    DomainCapture,
    DomainRevert,
    RevertDomainHandler,
    RollbackContext,
)
from swarmdeck.wire.types import int_to_rev

# Автор версий, созданных откатом: служебная подпись, а не владелец и не агент.
ROLLBACK_AUTHOR = uuid.UUID(int=21)


class PromptsDomainHandler:
    async def capture(self, session: AsyncSession, context: RollbackContext) -> DomainCapture:
        rows = (await session.scalars(select(PromptPointerRow).order_by(PromptPointerRow.kind, PromptPointerRow.name))).all()
        pointers = [{"kind": r.kind, "name": r.name, "version_id": str(r.version_id)} for r in rows]
        return DomainCapture(manifest={"pointers": pointers})

    async def revert(self, session: AsyncSession, context: RollbackContext, manifest: dict[str, Any]) -> DomainRevert:
        saved = {(p["kind"], p["name"]): p["version_id"] for p in manifest.get("pointers", [])}
        rows = (
            await session.scalars(
                select(PromptPointerRow).with_for_update().execution_options(populate_existing=True)
            )
        ).all()
        extra = False
        for row in rows:
            wanted = saved.get((row.kind, row.name))
            if wanted is None:
                extra = True
            elif wanted != str(row.version_id):
                await prompts.rollback(
                    session, kind=row.kind, name=row.name, version_id=wanted, author_id=ROLLBACK_AUTHOR,
                    expected_revision=int_to_rev(row.revision),
                )
        return DomainRevert(False, "new_targets_kept") if extra else DomainRevert(True)


_PROFILE_FIELDS = tuple(profiles.ProfileInput.model_fields)


class ConfigDomainHandler:
    """Конфигурация владельца: официальные домены и профили обхода. Созданные после точки профили не удаляются."""

    async def capture(self, session: AsyncSession, context: RollbackContext) -> DomainCapture:
        saved = [p.model_dump(mode="json") for p in await profiles.list_profiles(session, limit=1000)]
        return DomainCapture(manifest={"official_domains": await official_domains.list_domains(session), "profiles": saved})

    async def revert(self, session: AsyncSession, context: RollbackContext, manifest: dict[str, Any]) -> DomainRevert:
        wanted = set(manifest.get("official_domains", []))
        now = set(await official_domains.list_domains(session))
        for name in sorted(now - wanted):
            await official_domains.set_official(session, name, official=False)
        for name in sorted(wanted - now):
            await official_domains.set_official(session, name, official=True)
        # итог сверяется с точкой: правка, пришедшая во время отката, не должна быть выдана за «возвращено»
        final = set(await official_domains.list_domains(session))
        if final != wanted:
            return DomainRevert(False, "changed_concurrently")
        if "profiles" not in manifest:  # точка снята до того, как профили вошли в домен
            return DomainRevert(True)
        return await self._revert_profiles(session, manifest["profiles"])

    @staticmethod
    async def _revert_profiles(session: AsyncSession, saved: list[dict[str, Any]]) -> DomainRevert:
        by_id = {p["profile_id"]: p for p in saved}
        current = await profiles.list_profiles(session, limit=1000)
        for profile in current:
            wanted = by_id.get(profile.profile_id)
            if wanted is None:
                continue
            patch = {k: wanted[k] for k in _PROFILE_FIELDS if wanted[k] != profile.model_dump(mode="json")[k]}
            if patch:
                await profiles.update_profile(session, profile.profile_id, expected_revision=profile.revision, patch=patch)
        after = {p.profile_id: p.model_dump(mode="json") for p in await profiles.list_profiles(session, limit=1000)}
        if any(pid not in after or any(after[pid][k] != p[k] for k in _PROFILE_FIELDS) for pid, p in by_id.items()):
            return DomainRevert(False, "profiles_not_restored")
        return DomainRevert(False, "new_targets_kept") if set(after) - set(by_id) else DomainRevert(True)


def process_handlers() -> dict[str, RevertDomainHandler]:
    """Обработчики процесса: встроенные + `prompts`/`config`. Глобальный реестр не трогаем — тесты и другие вызывающие его не наследуют."""
    return {**DOMAIN_HANDLERS, "prompts": PromptsDomainHandler(), "config": ConfigDomainHandler()}
