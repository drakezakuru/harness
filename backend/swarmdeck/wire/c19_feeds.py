"""C19: реестр источников информации (feeds): платформа, язык, страна, размер; только чтение."""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, StrictBool, StrictStr, field_validator

from swarmdeck.wire.types import ID, Count, Revision, Time, text_max

TITLE_MAX = 200
NOTES_MAX = 2000
MAX_TAGS = 12
TAG_MAX = 40
_LANG = re.compile(r"[a-z]{2}")
_COUNTRY = re.compile(r"[A-Z]{2}")


class FeedPlatform(StrEnum):
    telegram = "telegram"
    lolz = "lolz"
    web = "web"
    rss = "rss"
    reddit = "reddit"
    x = "x"
    discord = "discord"
    other = "other"


class SizeClass(StrEnum):
    small = "small"
    medium = "medium"
    large = "large"
    unknown = "unknown"


class FeedHealth(StrEnum):
    ok = "ok"
    blocked = "blocked"
    error = "error"
    unknown = "unknown"
    session_missing = "session_missing"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FeedMeta(_Strict):
    """Поля, которые владелец задаёт и правит; адрес после создания не меняется."""

    title: text_max(TITLE_MAX)  # type: ignore[valid-type]
    language: StrictStr | None = None
    country: StrictStr | None = None
    size_class: SizeClass = SizeClass.unknown
    tags: list[text_max(TAG_MAX)] = []  # type: ignore[valid-type]
    notes: text_max(NOTES_MAX) | None = None  # type: ignore[valid-type]
    enabled: StrictBool = False

    @field_validator("title")
    @classmethod
    def _title(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("title")
        return value

    @field_validator("language")
    @classmethod
    def _language(cls, value: str | None) -> str | None:
        if value is not None and _LANG.fullmatch(value) is None:
            raise ValueError("language")
        return value

    @field_validator("country")
    @classmethod
    def _country(cls, value: str | None) -> str | None:
        if value is not None and _COUNTRY.fullmatch(value) is None:
            raise ValueError("country")
        return value

    @field_validator("tags")
    @classmethod
    def _tags(cls, value: list[str]) -> list[str]:
        cleaned = [t.strip().lower() for t in value]
        if len(cleaned) > MAX_TAGS or any(not t for t in cleaned) or len(set(cleaned)) != len(cleaned):
            raise ValueError("tags")
        return cleaned


class FeedInput(FeedMeta):
    platform: FeedPlatform
    url_or_handle: text_max(2048)  # type: ignore[valid-type]


class FeedPatch(_Strict):
    title: text_max(TITLE_MAX) | None = None  # type: ignore[valid-type]
    language: StrictStr | None = None
    country: StrictStr | None = None
    size_class: SizeClass | None = None
    tags: list[text_max(TAG_MAX)] | None = None  # type: ignore[valid-type]
    notes: text_max(NOTES_MAX) | None = None  # type: ignore[valid-type]
    enabled: StrictBool | None = None


class Feed(_Strict):
    feed_id: ID
    revision: Revision
    platform: FeedPlatform
    url_or_handle: str
    title: str
    language: str | None
    country: str | None
    size_class: SizeClass
    tags: list[str]
    notes: str | None
    enabled: bool
    health: FeedHealth
    health_detail: str | None
    last_run_at: Time | None
    last_ok_at: Time | None
    telegram_registry_id: ID | None
    lolz_source_ref: str | None
    created_at: Time


class FeedItem(_Strict):
    item_id: ID
    feed_id: ID
    external_id: str
    url: str | None
    title: str
    text: str
    published_at: Time | None
    fetched_at: Time


class Facets(_Strict):
    platform: dict[str, Count]
    language: dict[str, Count]
    country: dict[str, Count]
    size_class: dict[str, Count]


class FeedList(_Strict):
    schema_version: str = "0.2"
    items: list[Feed]
    facets: Facets


class FeedItemList(_Strict):
    schema_version: str = "0.2"
    items: list[FeedItem]


class RunReport(_Strict):
    status: str  # ok | blocked | error | session_missing | delegated
    new_items: Count = 0
    seen_items: Count = 0
    note: str | None = None


def feed_json(feed: Feed) -> dict[str, Any]:
    return feed.model_dump(mode="json")
