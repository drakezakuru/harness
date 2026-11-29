"""Источники шлюза из базы: домен ключей (C18) + модели источника. Секрет здесь не читается — только ссылка на него."""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

from sqlalchemy import Select, and_, any_, case, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.core.models.credentials import CredentialRow, SourceRow
from swarmdeck.core.models.source_models import SourceModelRow
from swarmdeck.gateway.models import CredentialPin, ModelSpec, SourceConfig
from swarmdeck.services import sources
from swarmdeck.wire.errors import ErrorCode, SwarmError

PROTOCOL = "openai_chat"
_LLM_CAPABILITIES = ["llm.free", "llm.paid"]


def _eligible() -> Select[tuple[SourceRow, CredentialRow, SourceModelRow]]:
    """Источник пригоден к маршрутизации: включён владельцем, здоров, выключатель замкнут, ключ жив и не истёк.

    Условия совпадают с тем, что домен ключей проверит при выдаче секрета, — отказ на dispatch остаётся редким.
    """
    return (
        select(SourceRow, CredentialRow, SourceModelRow)
        .join(CredentialRow, CredentialRow.credential_id == SourceRow.credential_id)
        .join(SourceModelRow, SourceModelRow.source_id == SourceRow.source_id)
        .where(
            SourceRow.protocol == PROTOCOL,
            SourceRow.manual_enabled.is_(True),
            SourceRow.health.in_(("healthy", "transient")),
            or_(SourceRow.breaker == "closed", sources.probe_ready()),  # cooldown вышел — источник пробуется (одна проба)
            or_(*(literal(name) == any_(SourceRow.capabilities) for name in _LLM_CAPABILITIES)),
            SourceModelRow.enabled.is_(True),
            SourceModelRow.alias == any_(SourceRow.model_aliases),
            CredentialRow.manual_enabled.is_(True),
            CredentialRow.health == "healthy",
            CredentialRow.secret_ciphertext.is_not(None),
            or_(CredentialRow.expires_at.is_(None), CredentialRow.expires_at > func.now()),
        )
        .order_by(
            # подтверждённо бесплатные раньше платных, затем дешёвые; порядок детерминирован
            case((and_(SourceModelRow.paid.is_(False), SourceModelRow.free_confirmed.is_(True), literal("llm.free") == any_(SourceRow.capabilities)), 0), else_=1),  # как в _spec: без llm.free бесплатным не считается
            SourceRow.output_price_usd_per_million.asc().nulls_last(),
            SourceRow.source_id,
        )
    )


def _spec(source: SourceRow, model: SourceModelRow) -> ModelSpec:
    free_source = "llm.free" in source.capabilities
    paid = model.paid or not free_source  # источник не объявил бесплатность — модель считается платной
    return ModelSpec(
        alias=model.alias,
        upstream_model=model.upstream_model,
        max_output_cap=model.max_output_cap,
        default_max_output=model.default_max_output,
        input_usd_per_mtok=source.input_price_usd_per_million,
        output_usd_per_mtok=source.output_price_usd_per_million,
        fixed_fee_usd=model.fixed_fee_usd,
        paid=paid,
        free_confirmed=model.free_confirmed and free_source and not paid,
        enforces_max_tokens=model.enforces_max_tokens,
        context_limit=model.context_limit,
    )


def _config(source: SourceRow, credential: CredentialRow, model: SourceModelRow) -> SourceConfig:
    return SourceConfig(
        probe=source.breaker != "closed",
        source_id=source.source_id,
        revision=source.revision,
        price_revision=source.price_revision,
        name=credential.provider,
        account_ref=f"{credential.provider}:{credential.label}"[:200],
        base_url=source.base_url,
        models={model.alias: _spec(source, model)},
        credential=CredentialPin(
            credential_id=credential.credential_id,
            credential_revision=credential.revision,
            secret_version=credential.secret_version,
            endpoint_policy_id=source.endpoint_policy_id,
        ),
    )


class DbSources:
    """`SourceResolver` на таблицах ключей и источников."""

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def candidates(self, model_alias: str) -> list[SourceConfig]:
        async with transaction(self._sessionmaker) as session:
            rows = (await session.execute(_eligible().where(SourceModelRow.alias == model_alias))).all()
        return [_config(source, credential, model) for source, credential, model in rows]

    async def known_alias(self, model_alias: str) -> bool:
        """Alias существует в конфигурации, даже если все его источники сейчас на cooldown.

        Без этого `candidates=[]` неотличимо от неизвестной модели: временная
        недоступность источника превращалась в `not_found` и останавливала run.
        """
        async with transaction(self._sessionmaker) as session:
            value = await session.scalar(
                select(func.count())
                .select_from(SourceModelRow)
                .join(SourceRow, SourceRow.source_id == SourceModelRow.source_id)
                .join(CredentialRow, CredentialRow.credential_id == SourceRow.credential_id)
                .where(
                    SourceModelRow.alias == model_alias,
                    SourceModelRow.alias == any_(SourceRow.model_aliases),
                    SourceModelRow.enabled.is_(True),
                    SourceRow.protocol == PROTOCOL,
                    SourceRow.manual_enabled.is_(True),
                    or_(*(literal(name) == any_(SourceRow.capabilities) for name in _LLM_CAPABILITIES)),
                    CredentialRow.manual_enabled.is_(True),
                )
            )
        return bool(value)

    async def pinned(self, source_id: uuid.UUID, alias: str) -> tuple[SourceConfig, ModelSpec]:
        """Выбранный владельцем источник и модель — без маршрутизации (для ручной сверки). Включены ключ и источник, ключ не мёртв и
        не истёк; здоровье `unverified` допустимо: техническая проверка и сверка — разные вещи."""
        async with transaction(self._sessionmaker) as session:
            row = (
                await session.execute(
                    select(SourceRow, CredentialRow, SourceModelRow)
                    .join(CredentialRow, CredentialRow.credential_id == SourceRow.credential_id)
                    .join(SourceModelRow, SourceModelRow.source_id == SourceRow.source_id)
                    .where(SourceRow.source_id == source_id, SourceModelRow.alias == alias)
                )
            ).first()
        if row is None:
            raise SwarmError(ErrorCode.not_found)
        source, credential, model = row
        if (
            source.protocol != PROTOCOL
            or not (source.manual_enabled and credential.manual_enabled and model.enabled)
            or credential.zone != "owner"
            or credential.health in ("dead", "exhausted")
            or credential.secret_ciphertext is None
            or (credential.expires_at is not None and credential.expires_at <= datetime.now(UTC))
        ):
            raise SwarmError(ErrorCode.forbidden, "Источник или ключ выключены, мертвы или не принадлежат владельцу.")
        config = _config(source, credential, model)
        return config, config.models[alias]

    async def claim_probe(self, source_id: uuid.UUID) -> bool:
        async with transaction(self._sessionmaker) as session:
            return await sources.claim_half_open(session, source_id)

    async def report_outcome(self, source_id: uuid.UUID, outcome: str, retry_after_ms: int | None = None) -> None:
        retry_after = None if retry_after_ms is None else timedelta(milliseconds=retry_after_ms)
        async with transaction(self._sessionmaker) as session:
            await sources.record_call_outcome(session, source_id, sources.CallOutcome(outcome), retry_after=retry_after)

    async def models(self) -> Iterable[tuple[str, ModelSpec]]:
        async with transaction(self._sessionmaker) as session:
            rows = (await session.execute(_eligible())).all()
        seen: dict[str, ModelSpec] = {}
        for source, _credential, model in rows:  # порядок маршрута: показывается спецификация первого кандидата
            seen.setdefault(model.alias, _spec(source, model))
        return sorted(seen.items())
