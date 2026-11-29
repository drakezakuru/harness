"""Chief history paging contract; legacy message fields are retained."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 100
ArchiveFilter = Literal["active", "archived", "all"]


class SessionView(BaseModel):
    session_id: UUID
    title: str
    created_at: datetime
    archived_at: datetime | None
    latest_activity_at: datetime
    mode: Literal["read_only", "plan_only", "full_access"] = "read_only"


class MessageView(BaseModel):
    id: UUID
    author: Literal["owner", "conductor", "system"]
    content: str
    plan: dict[str, Any] | None
    created_at: datetime


class SessionPage(BaseModel):
    sessions: list[SessionView]
    more: bool
    next_cursor: str | None


class MessagePage(BaseModel):
    # Chronological within each page; the next page contains older messages.
    messages: list[MessageView]
    more: bool
    next_cursor: str | None


class SessionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None = Field(default=None, max_length=200)
    archived: bool | None = None
    mode: Literal["read_only", "plan_only", "full_access"] | None = None
