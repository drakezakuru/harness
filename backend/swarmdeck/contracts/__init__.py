"""Общие API-контракты H-API v1 (этап 1 плана 05).

Пакет не меняет Wire v0.2 и не создаёт второго набора доменных DTO: он
версионирует интерфейсы вызовов и события, фиксирует права worker/CLI/панели
и служит общим источником fixtures для клиентских агентов.
"""

from __future__ import annotations

from swarmdeck.contracts.auth import (
    ALLOWED_OPERATIONS,
    AuthorizationDecision,
    CallerKind,
    authorize,
    can_call,
    required_auth_scheme,
)
from swarmdeck.contracts.events import EVENT_TYPES, EventEnvelopeV1
from swarmdeck.contracts.interfaces import INTERFACES, InterfaceSpec, interface, validate_request
from swarmdeck.contracts.operations import Operation
from swarmdeck.contracts.registry import CONTRACTS, ContractRegistry
from swarmdeck.contracts.version import CONTRACT_VERSION, parse_contract_version, version_compatible

__all__ = [
    "ALLOWED_OPERATIONS",
    "CONTRACTS",
    "CONTRACT_VERSION",
    "EVENT_TYPES",
    "INTERFACES",
    "AuthorizationDecision",
    "CallerKind",
    "ContractRegistry",
    "EventEnvelopeV1",
    "InterfaceSpec",
    "Operation",
    "authorize",
    "can_call",
    "interface",
    "parse_contract_version",
    "required_auth_scheme",
    "validate_request",
    "version_compatible",
]
