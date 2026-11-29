"""Типизированные модели набора скиллов роя.

Набор — это неизменяемая сущность: `slug`, версия, условия применения
(рой/модель/инструмент) и текст-инструкция. Модели не зависят от БД и от
формата сериализации; YAML разбирается в `loader.py`.
"""

from __future__ import annotations

import hashlib
import json
import re
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from dontdo.guards.secrets import find_in_text

SLUG_RE = re.compile(r"^[a-z0-9]+(?:[-_][a-z0-9]+)*$")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")


class ScopeAxis(StrEnum):
    """Оси скоупа, по которым проверяется применимость скилла."""

    SWARM = "swarm"
    MODEL = "model"
    TOOL = "tool"


class SkillContext(BaseModel):
    """Контекст агента: значения осей скоупа.

    Отсутствующее значение (`None`) означает, что ось в контексте не задана.
    Скилл, ограниченный по этой оси, к такому контексту не применяется —
    это исключает подмешивание чужих инструкций.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    swarm: str | None = None
    model: str | None = None
    tool: str | None = None


class SkillScope(BaseModel):
    """Условия применения. Пустая ось — «без ограничения» (глобальный скилл)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    swarms: tuple[str, ...] = ()
    models: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()

    @field_validator("swarms", "models", "tools", mode="before")
    @classmethod
    def _names(cls, value: Any) -> tuple[str, ...]:
        if value is None:
            return ()
        if isinstance(value, str):
            value = [value]
        items = tuple(str(item).strip() for item in value)
        if any(not NAME_RE.fullmatch(item) for item in items):
            raise ValueError("scope names must be [A-Za-z0-9._:-] identifiers")
        return tuple(sorted(set(items)))

    def is_empty(self) -> bool:
        return not (self.swarms or self.models or self.tools)

    def matches(self, context: SkillContext) -> bool:
        if self.swarms and (context.swarm is None or context.swarm not in self.swarms):
            return False
        if self.models and (context.model is None or context.model not in self.models):
            return False
        if self.tools and (context.tool is None or context.tool not in self.tools):
            return False
        return True

    def shares_constraint(self, other: SkillScope) -> bool:
        """Ограничивают ли оба скоупа одну и ту же ось пересекающимися значениями.

        Пустая ось — подразумеваемое «любое значение», поэтому сама по себе она
        конфликта не создаёт: скилл по рою и скилл по модели не спорят друг с
        другом. Два глобальных скилла (все оси пусты) считаются совпадающими.
        """
        pairs = ((self.swarms, other.swarms), (self.models, other.models), (self.tools, other.tools))
        for left, right in pairs:
            if left and right and (set(left) & set(right)):
                return True
        return self.is_empty() and other.is_empty()


class SkillSet(BaseModel):
    """Один неизменяемый набор скиллов."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    slug: str
    version: str
    applies: SkillScope = Field(default_factory=SkillScope)
    disabled: bool = False
    conflicts_with: tuple[str, ...] = ()
    origin: str | None = None
    instructions: str

    @field_validator("slug")
    @classmethod
    def _slug(cls, value: str) -> str:
        if not SLUG_RE.fullmatch(value):
            raise ValueError("slug must match [a-z0-9]+([-_][a-z0-9]+)*")
        return value

    @field_validator("version")
    @classmethod
    def _version(cls, value: str) -> str:
        if not VERSION_RE.fullmatch(value):
            raise ValueError("version must be MAJOR.MINOR.PATCH")
        return value

    @field_validator("conflicts_with", mode="before")
    @classmethod
    def _conflicts(cls, value: Any) -> tuple[str, ...]:
        if value is None:
            return ()
        if isinstance(value, str):
            value = [value]
        items = tuple(str(item).strip() for item in value)
        if any(not SLUG_RE.fullmatch(item) for item in items):
            raise ValueError("conflict slug is invalid")
        if len(set(items)) != len(items):
            raise ValueError("conflict slugs must be unique")
        return tuple(sorted(items))

    @field_validator("instructions")
    @classmethod
    def _instructions(cls, value: str) -> str:
        cleaned = value.rstrip()
        if not cleaned.strip():
            raise ValueError("instructions must not be empty")
        if find_in_text(cleaned):
            raise ValueError("instructions must not contain secret-like material")
        return cleaned

    @model_validator(mode="after")
    def _self_conflict(self) -> SkillSet:
        if self.slug in self.conflicts_with:
            raise ValueError("a skill set cannot conflict with itself")
        return self

    @property
    def version_key(self) -> tuple[int, int, int]:
        major, minor, patch = (int(part) for part in self.version.split("."))
        return major, minor, patch

    def is_visible(self, context: SkillContext) -> bool:
        return not self.disabled and self.applies.matches(context)

    def canonical(self) -> dict[str, Any]:
        """Каноническое представление для хеширования и idempotency."""
        return {
            "slug": self.slug,
            "version": self.version,
            "applies": {
                "swarms": list(self.applies.swarms),
                "models": list(self.applies.models),
                "tools": list(self.applies.tools),
            },
            "disabled": self.disabled,
            "conflicts_with": list(self.conflicts_with),
            "origin": self.origin,
            "instructions": self.instructions,
        }

    def fingerprint(self) -> str:
        payload = json.dumps(self.canonical(), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class SkillConflict(BaseModel):
    """Детерминированно найденный конфликт двух наборов."""

    model_config = ConfigDict(frozen=True)

    first: str
    second: str
    reason: str

    @classmethod
    def make(cls, left: SkillSet, right: SkillSet, reason: str) -> SkillConflict:
        first, second = sorted((left.slug, right.slug))
        return cls(first=first, second=second, reason=reason)

    @property
    def pair(self) -> tuple[str, str]:
        return self.first, self.second


class SkillLoadError(ValueError):
    """Некорректный YAML набора скиллов."""
