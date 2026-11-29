"""Wire DTOs for C18; secret material is deliberately excluded."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, StrictBool, StrictStr

from swarmdeck.wire.types import ID, Revision, Time


class CredentialZone(StrEnum):
    owner = "owner"
    harvested = "harvested"


class CredentialKind(StrEnum):
    api_key = "api_key"
    bridge = "bridge"
    proxy = "proxy"
    search = "search"
    session = "session"


class TechnicalHealth(StrEnum):
    unverified = "unverified"
    healthy = "healthy"
    dead = "dead"
    exhausted = "exhausted"
    transient = "transient"


class SourceKind(StrEnum):
    provider = "provider"
    bridge = "bridge"


class SourceProtocol(StrEnum):
    openai_chat = "openai_chat"
    anthropic_messages = "anthropic_messages"


class BreakerState(StrEnum):
    closed = "closed"
    open = "open"
    half_open = "half_open"


class CredentialPurpose(StrEnum):
    task = "task"
    credential_check = "credential_check"
    verify = "verify"
    claim = "claim"
    reconciliation = "reconciliation"
    system = "system"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CredentialRead(_Strict):
    credential_id: ID
    revision: Revision
    zone: CredentialZone
    provider: StrictStr
    kind: CredentialKind
    mask: StrictStr
    manual_enabled: StrictBool
    technical_health: TechnicalHealth
    expires_at: Time | None
    source_ids: list[ID]
    secret_version: Revision


class SourceRead(_Strict):
    source_id: ID
    revision: Revision
    credential_id: ID
    endpoint_policy_id: ID
    protocol: SourceProtocol
    model_aliases: list[StrictStr]
    capabilities: list[StrictStr]
    manual_enabled: StrictBool
    breaker: BreakerState
    retry_at: Time | None
    technical_health: TechnicalHealth


@dataclass(frozen=True, slots=True)
class SecretReference:
    """Внутренняя ссылка trusted adapter без секретного значения."""

    credential_id: ID
    zone: CredentialZone
    secret_version: Revision
    endpoint_policy_id: ID
    purpose: CredentialPurpose
