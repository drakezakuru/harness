"""C13: DTO брокера браузерных сессий."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator, model_validator

from swarmdeck.wire.types import ID, Count, Revision, Time, text_max


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class BrowserState(StrEnum):
    allocating = "allocating"
    active_agent = "active_agent"
    handoff_pending = "handoff_pending"
    active_owner = "active_owner"
    resume_pending = "resume_pending"
    suspended = "suspended"
    lost = "lost"
    closing = "closing"
    closed = "closed"


class BrowserMode(StrEnum):
    observe = "observe"
    interact = "interact"


class BrowserOperationKind(StrEnum):
    navigate = "navigate"
    click = "click"
    type = "type"
    extract = "extract"
    screenshot = "screenshot"
    download = "download"
    close = "close"


class BrowserLease(_Strict):
    session_id: ID
    task_id: ID
    run_id: ID
    lease_epoch: Revision
    resource_lease_ref: ID | None
    revision: Revision
    state: BrowserState
    mode: BrowserMode
    expires_at: Time
    policy_version: StrictStr


class SessionOpen(_Strict):
    mode: BrowserMode
    purpose: text_max(512)  # type: ignore[valid-type]
    ttl_seconds: Count = Field(default=300, le=3600)


class LocatorKind(StrEnum):
    css = "css"
    role = "role"
    text = "text"


class Locator(_Strict):
    kind: LocatorKind
    value: text_max(2048)  # type: ignore[valid-type]


class NavigateArgs(_Strict):
    url: text_max(2048)  # type: ignore[valid-type]


class ClickArgs(_Strict):
    locator: Locator


class TypeArgs(_Strict):
    locator: Locator
    text: text_max(4096) | None = None  # type: ignore[valid-type]
    secret_ref: ID | None = None

    @model_validator(mode="after")
    def _one_value(self) -> TypeArgs:
        if (self.text is None) == (self.secret_ref is None):
            raise ValueError("one_type_value")
        return self


class ExtractArgs(_Strict):
    max_chars: Count = Field(default=20_000, le=100_000)


class ScreenshotArgs(_Strict):
    pass


class DownloadArgs(_Strict):
    locator: Locator


class CloseArgs(_Strict):
    pass


_ARGS: dict[BrowserOperationKind, type[_Strict]] = {
    BrowserOperationKind.navigate: NavigateArgs,
    BrowserOperationKind.click: ClickArgs,
    BrowserOperationKind.type: TypeArgs,
    BrowserOperationKind.extract: ExtractArgs,
    BrowserOperationKind.screenshot: ScreenshotArgs,
    BrowserOperationKind.download: DownloadArgs,
    BrowserOperationKind.close: CloseArgs,
}


class SessionOperation(_Strict):
    page_ref: ID | None = None
    kind: BrowserOperationKind
    args: _Strict

    @field_validator("args", mode="before")
    @classmethod
    def _typed_args(cls, value: Any, info: Any) -> _Strict:
        kind = info.data.get("kind")
        if kind is None:
            raise ValueError("operation_kind")
        return _ARGS[BrowserOperationKind(kind)].model_validate(value)


class BrowserObservation(_Strict):
    session_id: ID
    revision: Revision
    page_ref: ID | None
    final_url: text_max(2048) | None  # type: ignore[valid-type]
    observed_at: Time
    text: text_max(100_000) | None  # type: ignore[valid-type]
    link_refs: list[ID] = Field(default_factory=list, max_length=256)
    artifact_refs: list[ID] = Field(default_factory=list, max_length=32)
    evidence_ref: ID | None = None
    limitations: list[text_max(256)] = Field(default_factory=list, max_length=32)  # type: ignore[valid-type]


class HandoffRequest(_Strict):
    expected_revision: Revision
    owner_note: text_max(512) | None = None  # type: ignore[valid-type]


class HandoffReturn(_Strict):
    expected_revision: Revision

