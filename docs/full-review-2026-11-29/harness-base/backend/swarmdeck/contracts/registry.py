"""Реестр версионированных контрактов: имя + версия → строгая pydantic-модель.

Один реестр на события/интерфейсы: клиент и сервер запрашивают контракт по имени и
версии, а не гадают по форме JSON. Неизвестная/несовместимая версия —
``unsupported_schema``, невалидное тело — ``validation_error`` без эха значений.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from swarmdeck.contracts.version import CONTRACT_VERSION, parse_contract_version, version_compatible
from swarmdeck.wire.canonical import strict_json_loads
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_validation

_NAME_RE = re.compile(r"[a-z][a-z0-9_.]{0,63}")


@dataclass(frozen=True)
class RegisteredContract:
    name: str
    version: str
    model: type[BaseModel]


class ContractRegistry:
    def __init__(self) -> None:
        self._contracts: dict[tuple[str, str], RegisteredContract] = {}

    def register(
        self, name: str, model: type[BaseModel], version: str = CONTRACT_VERSION
    ) -> RegisteredContract:
        if _NAME_RE.fullmatch(name) is None:
            raise ValueError("invalid_contract_name")
        parse_contract_version(version)
        key = (name, version)
        existing = self._contracts.get(key)
        if existing is not None:
            if existing.model is not model:
                raise ValueError("contract_name_collision")
            return existing
        entry = RegisteredContract(name=name, version=version, model=model)
        self._contracts[key] = entry
        return entry

    def supports(self, name: str, version: str = CONTRACT_VERSION) -> bool:
        try:
            self.resolve(name, version)
        except SwarmError:
            return False
        return True

    def resolve(self, name: str, version: str = CONTRACT_VERSION) -> RegisteredContract:
        parse_contract_version(version)
        matches = [
            entry
            for (registered_name, registered_version), entry in self._contracts.items()
            if registered_name == name and version_compatible(version, registered_version)
        ]
        if not matches:
            raise SwarmError(ErrorCode.unsupported_schema)
        return max(matches, key=lambda entry: parse_contract_version(entry.version))

    def parse(
        self, name: str, raw: bytes | str | dict[str, Any], *, version: str = CONTRACT_VERSION
    ) -> BaseModel:
        entry = self.resolve(name, version)
        try:
            data = strict_json_loads(raw) if isinstance(raw, (bytes, str)) else raw
        except (ValueError, UnicodeError) as exc:
            raise SwarmError(ErrorCode.validation_error) from exc
        try:
            return entry.model.model_validate(data)
        except ValidationError as exc:
            raise error_from_validation(exc) from exc

    def entries(self) -> tuple[RegisteredContract, ...]:
        return tuple(sorted(self._contracts.values(), key=lambda item: (item.name, item.version)))


CONTRACTS = ContractRegistry()

__all__ = ["CONTRACTS", "ContractRegistry", "RegisteredContract"]
