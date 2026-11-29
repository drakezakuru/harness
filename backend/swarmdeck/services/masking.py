"""Маскировка при показе: только совпадения шаблонов проекта; хранение остаётся сырым."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

MASK = "«скрыто»"
PATTERNS_MAX = 20
PATTERN_LEN_MAX = 200
SAMPLE_PATTERNS = (r"sk-[A-Za-z0-9_-]{16,}", r"ghp_[A-Za-z0-9]{20,}", r"AKIA[0-9A-Z]{16}")


def _invalid(field: str, code: str) -> SwarmError:
    return SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field=field, code=code)])


def validate_patterns(value: object) -> list[str]:
    if not isinstance(value, list) or len(value) > PATTERNS_MAX:
        raise _invalid("mask_patterns", "invalid_list")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item or len(item) > PATTERN_LEN_MAX:
            raise _invalid("mask_patterns", "invalid_pattern")
        try:
            compiled = re.compile(item)
        except re.error:
            raise _invalid("mask_patterns", "invalid_regex") from None
        if compiled.match(""):
            raise _invalid("mask_patterns", "matches_empty")
        result.append(item)
    return result


def mask(text: str, patterns: Iterable[str]) -> str:
    for pattern in patterns:
        text = re.sub(pattern, MASK, text)
    return text


def mask_value(value: Any, patterns: list[str]) -> Any:
    if not patterns:
        return value
    if isinstance(value, str):
        return mask(value, patterns)
    if isinstance(value, list):
        return [mask_value(v, patterns) for v in value]
    if isinstance(value, dict):
        return {k: mask_value(v, patterns) for k, v in value.items()}
    return value
