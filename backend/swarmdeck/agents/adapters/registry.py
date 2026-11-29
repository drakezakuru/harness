"""Цепочка кодеров владельца: порядок `opencode → omp → zcode` (`pi` — запасной), команды задаёт конфигурация.

Реальные ключи запуска CLI не проверялись (проба версий AGENT-06 — отдельно, после разрешения); этот слой лишь строго
разбирает конфигурацию и не придумывает аргументы за программы.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any

from swarmdeck.agents.adapters.base import CliSpec
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

CHAIN_ORDER = ("opencode", "omp", "zcode")
KNOWN = frozenset({*CHAIN_ORDER, "pi"})
MAX_TIMEOUT = 6 * 3600.0
# запускаются как есть внутри песочницы: оболочки и универсальные интерпретаторы цепочкой CLI-кодера не задаются (цепочку правит владелец
# через панель; это страховка от ошибки и от подмены, а граница исполнения — сама песочница)
FORBIDDEN_PROGRAMS = frozenset({
    "sh", "bash", "dash", "zsh", "ash", "ksh", "csh", "tcsh", "fish", "env", "busybox", "python", "python3", "perl", "ruby", "node",
    "php", "lua", "sudo", "su", "nsenter", "chroot", "eval", "exec", "xargs", "nohup",
})


def _bad(field: str) -> SwarmError:
    return SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field=field, code="invalid")])


def _spec(name: str, raw: Any) -> CliSpec:
    if not isinstance(raw, Mapping) or set(raw) - {"argv", "timeout_s", "required_outputs"}:
        raise _bad(name)
    argv = raw.get("argv")
    if not isinstance(argv, Sequence) or isinstance(argv, str) or not argv or len(argv) > 64 or not all(
        isinstance(a, str) and a and len(a) <= 2048 and "\x00" not in a for a in argv
    ):
        raise _bad(f"{name}.argv")
    timeout = raw.get("timeout_s", 1800.0)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= timeout <= MAX_TIMEOUT:
        raise _bad(f"{name}.timeout_s")
    outputs = raw.get("required_outputs", [])
    if not isinstance(outputs, Sequence) or isinstance(outputs, str) or len(outputs) > 32:
        raise _bad(f"{name}.required_outputs")
    for path in outputs:
        parts = PurePosixPath(path).parts if isinstance(path, str) else ("..",)
        if not path or PurePosixPath(path).is_absolute() or ".." in parts or "\x00" in path:
            raise _bad(f"{name}.required_outputs")  # результат — только внутри рабочего каталога
    return CliSpec(name, tuple(argv), float(timeout), tuple(outputs))


def forbid_generic_programs(specs: Sequence[CliSpec]) -> None:
    """Для записи цепочки владельцем: оболочки и универсальные интерпретаторы не принимаются (читать существующий файл это не мешает)."""
    for spec in specs:
        if PurePosixPath(spec.argv[0]).name.lower() in FORBIDDEN_PROGRAMS:
            raise _bad(f"{spec.name}.argv")


def parse_chain(config: Mapping[str, Any]) -> list[CliSpec]:
    """`{"opencode": {...}, "omp": {...}}` → спецификации в порядке цепочки; неизвестное имя — ошибка, пропущенные — не берутся."""
    unknown = set(config) - KNOWN
    if unknown:
        raise _bad(sorted(unknown)[0])
    order = [name for name in (*CHAIN_ORDER, "pi") if name in config]
    return [_spec(name, config[name]) for name in order]
