"""C0: детерминированная сериализация и hash команд (`cmdhash-1`), строгий разбор JSON."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from swarmdeck import WIRE_VERSION

HASH_VERSION = "cmdhash-1"


def _reject_constant(name: str) -> Any:
    raise ValueError(f"json constant {name}")


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def strict_json_loads(data: str | bytes) -> Any:
    """UTF-8 JSON без повтора ключей и без NaN/Infinity (C0)."""
    if isinstance(data, bytes):
        data = data.decode("utf-8")
    return json.loads(data, object_pairs_hook=_no_duplicates, parse_constant=_reject_constant)


def _check_canonical(obj: Any) -> None:
    if isinstance(obj, float):
        raise TypeError("float запрещён в каноническом JSON")
    if isinstance(obj, dict):
        for key, value in obj.items():
            if not isinstance(key, str):
                raise TypeError("ключ объекта должен быть строкой")
            _check_canonical(value)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _check_canonical(item)
    elif obj is not None and not isinstance(obj, (str, int, bool)):
        raise TypeError(f"тип {type(obj).__name__} не сериализуется")


def canonical_json(obj: Any) -> bytes:
    """Ключи по code point, UTF-8 без BOM, компактно, экранируются только обязательные символы."""
    _check_canonical(obj)
    return json.dumps(
        obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False
    ).encode("utf-8")


def command_hash(
    *,
    command_kind: str,
    target_id: str | None,
    expected_revision: str | None,
    payload: dict[str, Any],
    wire_version: str = WIRE_VERSION,
) -> str:
    """`sha256:<hex>` по `{wire_version,command_kind,target_id,expected_revision,payload}`.

    Set-массивы и optional-defaults вызывающий нормализует до вызова (сортировка ID по UUID).
    Транспортные поля (correlation, session) в hash не входят.
    """
    body = {
        "wire_version": wire_version,
        "command_kind": command_kind,
        "target_id": target_id,
        "expected_revision": expected_revision,
        "payload": payload,
    }
    return "sha256:" + hashlib.sha256(canonical_json(body)).hexdigest()
