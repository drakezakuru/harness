"""Версионирование общих API-контрактов (этап 1 плана 05).

Версия контракта независима от ``wire`` (``0.2``): меняется контракт интерфейса,
а не транспортная схема команд. Внутри одного мажора допускаются только
аддитивные изменения; клиент с ``minor`` старше серверного получает
``unsupported_schema``, а не молча интерпретирует незнакомое поле.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

CONTRACT_VERSION = "1.0.0"
CONTRACT_MAJOR = 1
CONTRACT_HEADER = "x-contract-version"

_VERSION_RE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


def parse_contract_version(value: str) -> tuple[int, int, int]:
    """Строгая форма ``major.minor.patch``; ``1.0`` и ``v1.0.0`` не принимаются."""
    if not isinstance(value, str) or _VERSION_RE.fullmatch(value) is None:
        raise ValueError("invalid_contract_version")
    major, minor, patch = (int(part) for part in value.split("."))
    return major, minor, patch


def version_compatible(requested: str, current: str = CONTRACT_VERSION) -> bool:
    """Совместимость по правилу мажора: ``1.0.x`` ↔ ``1.4.x`` да, ``1.4`` → ``1.2`` нет."""
    req_major, req_minor, _ = parse_contract_version(requested)
    cur_major, cur_minor, _ = parse_contract_version(current)
    return req_major == cur_major and req_minor <= cur_minor


def header_version(headers: Mapping[str, str]) -> str | None:
    """Версия из заголовка клиента; пустое значение приравнивается к отсутствию."""
    for key, value in headers.items():
        if key.lower() == CONTRACT_HEADER:
            return value or None
    return None


__all__ = [
    "CONTRACT_HEADER",
    "CONTRACT_MAJOR",
    "CONTRACT_VERSION",
    "header_version",
    "parse_contract_version",
    "version_compatible",
]
