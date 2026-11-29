"""SearchProfile (Wire v0.2, «Поисковые расписания»): что и откуда ищет суточный обход.

Отклонение от Wire: вместо `source_ids` — `source_refs` (адрес страницы или канала), потому что реестра источников обхода с
ID пока нет (`РЕШЕНИЯ-СОНЕТА` №85); при появлении реестра поле заменяется без изменения остальных."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, StrictBool, StrictStr, field_validator, model_validator

from swarmdeck.wire.c10_findings import Geo, OfferKind
from swarmdeck.wire.types import ID, Count, DecimalQuantity, Revision, text_max

Short = text_max(512)
Long = text_max(4096)
MAX_SOURCES = 50
MAX_SOURCES_CHARS = 16_000  # вместе с остальным текстом поручение обхода должно уместиться в цель задачи (32 КиБ)
MAX_LANGUAGES = 10


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MinAmount(_Strict):
    amount: DecimalQuantity
    unit: Short  # type: ignore[valid-type]
    period: Short  # type: ignore[valid-type]


class ProfileFilters(_Strict):
    only_no_card: StrictBool = False
    min_amount: MinAmount | None = None
    geo_allow: list[Geo] | None = None
    max_age_days: Count | None = None


class ProfileInput(_Strict):
    """Поля, которые задаёт владелец; идентификатор и ревизию назначает сервер."""

    name: Short  # type: ignore[valid-type]
    categories: list[OfferKind]
    languages: list[text_max(16)] = []  # type: ignore[valid-type]
    source_refs: list[text_max(2048)] = []  # type: ignore[valid-type]
    filters: ProfileFilters = ProfileFilters()
    free_text: Long | None = None  # type: ignore[valid-type]
    schedule: dict[str, Any] | None = None
    enabled: StrictBool = True

    @field_validator("categories")
    @classmethod
    def _categories(cls, value: list[OfferKind]) -> list[OfferKind]:
        if not value or len(set(value)) != len(value):
            raise ValueError("categories")
        return value

    @field_validator("languages")
    @classmethod
    def _languages(cls, value: list[str]) -> list[str]:
        if len(value) > MAX_LANGUAGES or len(set(value)) != len(value):
            raise ValueError("languages")
        return value

    @field_validator("source_refs")
    @classmethod
    def _sources(cls, value: list[str]) -> list[str]:
        if len(value) > MAX_SOURCES or len(set(value)) != len(value) or any(not v.strip() for v in value) or sum(map(len, value)) > MAX_SOURCES_CHARS:
            raise ValueError("source_refs")
        return value

    @model_validator(mode="after")
    def _name(self) -> ProfileInput:
        if not self.name.strip():
            raise ValueError("name")
        return self


class SearchProfile(ProfileInput):
    profile_id: ID
    revision: Revision


__all__ = ["MinAmount", "ProfileFilters", "ProfileInput", "SearchProfile", "StrictStr"]
