"""Read-only owner inbox contract; the source for generated panel types."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

InboxKind = Literal["question", "approval", "claim_blocker"]


class InboxDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class InboxReference(InboxDTO):
    source: Literal["task", "question", "approval", "claim", "finding"]
    source_id: str
    state: str | None
    revision: str | None


class InboxAction(InboxDTO):
    """Navigation only. Mutations keep their existing domain contracts."""

    kind: Literal["open_context"]
    label: str
    href: str


class InboxChoice(InboxDTO):
    choice_id: str
    label: str


class InboxTarget(InboxDTO):
    type: str
    id: str
    revision: str | None


class InboxRecord(InboxDTO):
    id: str
    kind: InboxKind
    source: InboxReference
    context: list[InboxReference]
    target: InboxTarget | None
    title: str
    text: str
    choices: list[InboxChoice]
    created_at: datetime | None
    updated_at: datetime | None
    expires_at: datetime | None
    actions: list[InboxAction]


class InboxCounts(InboxDTO):
    question: int = Field(ge=0)
    approval: int = Field(ge=0)
    claim_blocker: int = Field(ge=0)


class InboxAvailability(InboxDTO):
    source: Literal["questions", "approvals", "claims"]
    status: Literal["available", "unavailable"]
    observed_at: datetime | None


class InboxPage(InboxDTO):
    schema_version: Literal["0.2"] = "0.2"
    items: list[InboxRecord]
    total: int = Field(ge=0)
    counts: InboxCounts
    next_cursor: str | None
    observed_at: datetime
    availability: list[InboxAvailability]
