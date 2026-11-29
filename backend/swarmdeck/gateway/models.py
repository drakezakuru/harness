"""Конфигурация источников моделей для шлюза: тарифы, пределы, секрет без утечки в repr."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Protocol


class Secret:
    """Значение секрета, которое не попадает в repr, логи и исключения."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(<redacted>)"

    __str__ = __repr__


@dataclass(frozen=True)
class ModelSpec:
    """Модель источника: что обеспечивает endpoint и сколько это стоит.

    `None` в цене — цена неизвестна (платный dispatch невозможен, это не 0). `max_output_cap` — предел
    выхода, который источник гарантированно соблюдает; без него доказуемой верхней оценки нет.
    """

    alias: str
    upstream_model: str
    max_output_cap: int
    default_max_output: int
    input_usd_per_mtok: Decimal | None
    output_usd_per_mtok: Decimal | None
    fixed_fee_usd: Decimal = Decimal(0)
    paid: bool = True
    free_confirmed: bool = False
    enforces_max_tokens: bool = True
    context_limit: int | None = None

    @property
    def requires_reservation(self) -> bool:
        return self.paid or not self.free_confirmed


@dataclass(frozen=True)
class CredentialPin:
    """Секрет в домене ключей и точные ревизии, при которых источник был выбран: устаревшие — не отправляются."""

    credential_id: uuid.UUID
    credential_revision: int
    secret_version: int
    endpoint_policy_id: uuid.UUID


@dataclass(frozen=True)
class SourceConfig:
    """Источник маршрута. Ключ — либо готовый (`api_key`, тесты и стенд), либо ссылка в домен ключей (`credential`):
    такой секрет читается только в транзакции dispatch и с записью в аудит."""

    source_id: uuid.UUID
    revision: int
    price_revision: int
    name: str
    base_url: str
    models: Mapping[str, ModelSpec]
    api_key: Secret | None = field(default=None, repr=False)
    credential: CredentialPin | None = None
    probe: bool = False  # источник на половинной пробе: перед использованием нужно выиграть CAS-lease (`claim_probe`)
    account_ref: str | None = None  # несекретная подпись ключа («провайдер:метка») — разрез расхода «по ключам»


class SourceResolver(Protocol):
    """Поставщик кандидатов маршрута; боевой — на таблицах ключей/источников (C18)."""

    async def candidates(self, model_alias: str) -> list[SourceConfig]: ...

    async def known_alias(self, model_alias: str) -> bool: ...

    async def models(self) -> Iterable[tuple[str, ModelSpec]]: ...


class StaticSources:
    """Фиксированный набор источников (тесты и локальный стенд)."""

    def __init__(self, *sources: SourceConfig) -> None:
        self._sources = list(sources)

    async def candidates(self, model_alias: str) -> list[SourceConfig]:
        return [s for s in self._sources if model_alias in s.models]

    async def known_alias(self, model_alias: str) -> bool:
        return any(model_alias in s.models for s in self._sources)

    async def models(self) -> Iterable[tuple[str, ModelSpec]]:
        seen: dict[str, ModelSpec] = {}
        for source in self._sources:
            for alias, spec in source.models.items():
                seen.setdefault(alias, spec)
        return sorted(seen.items())
