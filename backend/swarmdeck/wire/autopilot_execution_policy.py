"""Owner-editable autopilot policy and sanitized declared model catalog."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr

from swarmdeck.wire.types import ID, Time

PolicyRevision = Annotated[StrictStr, Field(pattern=r'^[1-9][0-9]{0,18}$', max_length=19)]
ModelReference = Annotated[StrictStr, Field(pattern=r'^(?:zb|own)/[A-Za-z0-9][A-Za-z0-9_.:+-]{0,127}$', max_length=132)]


class AutopilotModels(BaseModel):
    model_config = ConfigDict(extra='forbid')
    primary_model: ModelReference
    fallback_models: Annotated[list[ModelReference], Field(max_length=5)]


class AutopilotSelections(BaseModel):
    model_config = ConfigDict(extra='forbid')
    panel: AutopilotModels
    harness: AutopilotModels


class AutopilotExecutionSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')
    context_tokens: Annotated[StrictInt, Field(ge=32000, le=1000000)]
    auto_compact: StrictBool
    primary_attempts: Annotated[StrictInt, Field(ge=1, le=10)]
    fallback_attempts: Annotated[StrictInt, Field(ge=0, le=5)]
    autopilots: AutopilotSelections


class AutopilotExecutionPolicy(BaseModel):
    model_config = ConfigDict(extra='forbid')
    schema_version: Literal['0.2'] = '0.2'
    revision: PolicyRevision
    settings: AutopilotExecutionSettings
    updated_at: Time | None


class AutopilotExecutionPolicyUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_revision: PolicyRevision
    command_id: ID
    settings: AutopilotExecutionSettings


class ExecutionModel(BaseModel):
    model_config = ConfigDict(extra='forbid')
    ref: ModelReference
    registered: StrictBool
    declared: StrictBool
    selectable: StrictBool
    # Listing is not an execution availability or model identity probe.
    available: None = None
    context_tokens: Annotated[StrictInt, Field(gt=0)] | None
    output_tokens: Annotated[StrictInt, Field(gt=0)] | None


class ExecutionModels(BaseModel):
    model_config = ConfigDict(extra='forbid')
    schema_version: Literal['0.2'] = '0.2'
    models: list[ExecutionModel]
    updated_at: Time
