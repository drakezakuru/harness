"""Owner API contract for the single persisted desktop-test resource profile."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from swarmdeck.wire.types import ID, Time

ProfileRevision = Annotated[StrictStr, Field(pattern=r'^[1-9][0-9]{0,18}$', max_length=19)]


class DesktopResourceLimits(BaseModel):
    model_config = ConfigDict(extra='forbid')

    tasks_max: Annotated[StrictInt, Field(ge=32, le=1024)]
    memory_max_mib: Annotated[StrictInt, Field(ge=512, le=6144)]
    cpu_quota_percent: Annotated[StrictInt, Field(ge=25, le=400)]


class DesktopResourceProfile(BaseModel):
    model_config = ConfigDict(extra='forbid')

    schema_version: Literal['0.2'] = '0.2'
    revision: ProfileRevision
    limits: DesktopResourceLimits
    updated_at: Time | None


class DesktopResourceProfileUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')

    expected_revision: ProfileRevision
    command_id: ID
    limits: DesktopResourceLimits
