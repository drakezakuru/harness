"""C14: NetworkReadiness, FlowSpec и входной отчёт проверяющего."""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictStr, model_validator

from swarmdeck.wire.types import ID, Count, Digest, Epoch, Revision, Time, text_max

_NAME_RE = re.compile(r"[a-z][a-z0-9_.-]{1,63}")
MAX_FLOWS = 64


def _check_name(value: str) -> str:
    if _NAME_RE.fullmatch(value) is None:
        raise ValueError("name")
    return value


# flow_id, ссылка назначения и среда — короткие имена из закрытой конфигурации, не URL и не подсеть
Name = Annotated[StrictStr, AfterValidator(_check_name)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DockerBackend(StrEnum):
    iptables = "iptables"
    nftables = "nftables"


class Ipv4Result(StrEnum):
    verified = "verified"
    failed = "failed"


class Ipv6Result(StrEnum):
    verified = "verified"
    disabled_verified = "disabled_verified"
    failed = "failed"


class FlowOutcome(StrEnum):
    allow_verified = "allow_verified"
    deny_verified = "deny_verified"
    failed = "failed"


class FlowDecision(StrEnum):
    allow = "allow"
    deny = "deny"


class FlowTransport(StrEnum):
    tcp = "tcp"
    udp = "udp"
    unix = "unix"


class AddressFamily(StrEnum):
    ipv4 = "ipv4"
    ipv6 = "ipv6"
    unix = "unix"


class ReadinessState(StrEnum):
    ready = "ready"
    not_ready = "not_ready"


EXPECTED_OUTCOME = {FlowDecision.allow: FlowOutcome.allow_verified, FlowDecision.deny: FlowOutcome.deny_verified}


class FlowSpec(_Strict):
    flow_id: Name
    source_service: Name
    destination_ref: Name
    transport: FlowTransport
    port: Count | None
    address_family: AddressFamily
    purpose: text_max(256)  # type: ignore[valid-type]
    decision: FlowDecision

    @model_validator(mode="after")
    def _shape(self) -> FlowSpec:
        if self.transport is FlowTransport.unix:
            if self.port is not None or self.address_family is not AddressFamily.unix:
                raise ValueError("unix_flow")
        elif self.port is None or not 1 <= self.port <= 65535 or self.address_family is AddressFamily.unix:
            raise ValueError("port_flow")
        return self


class FlowResult(_Strict):
    flow_id: Name
    result: FlowOutcome
    evidence_id: ID


class NetworkReadiness(_Strict):
    readiness_id: ID
    revision: Revision
    boot_id: ID
    restore_epoch: Epoch
    network_generation: Epoch
    policy_digest: Digest
    docker_backend: DockerBackend
    resource_profile_revision: Revision
    ipv4: Ipv4Result
    ipv6: Ipv6Result
    flow_results: list[FlowResult]
    verified_at: Time
    expires_at: Time
    state: ReadinessState
    limitations: list[str]
    environment: Name


class ReadinessReport(_Strict):
    """Факты, которые сообщает проверяющий (01/11). Состояние, время и срок назначает сервис, не отправитель."""

    environment: Name
    boot_id: ID
    restore_epoch: Epoch
    network_generation: Epoch
    policy_digest: Digest
    docker_backend: DockerBackend
    resource_profile_revision: Revision
    ipv4: Ipv4Result
    ipv6: Ipv6Result
    flow_results: list[FlowResult] = Field(max_length=MAX_FLOWS)
    limitations: list[text_max(256)] = Field(default_factory=list, max_length=16)  # type: ignore[valid-type]

    @model_validator(mode="after")
    def _unique_flows(self) -> ReadinessReport:
        ids = [flow.flow_id for flow in self.flow_results]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate_flow")
        return self
