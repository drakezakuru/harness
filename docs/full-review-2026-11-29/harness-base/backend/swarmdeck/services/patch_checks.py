"""OPS-04: статические проверки результата наложения патча — без запуска чужого кода.

Патч накладывается на заготовку в памяти; для каждого изменённого файла считается digest результата, а `.py` и `.json` проверяются
разбором (`ast.parse`, `json.loads`): код не исполняется и не импортируется. Остальные типы пропускаются с пометкой.
Запуск тестов и сборки в песочнице сюда не входит: им нужна служба хоста с отдельной политикой (см. docs/РЕШЕНИЯ-ДЖЕВА.md, Ж36)."""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
from typing import Any

from swarmdeck.services import patch_check

MAX_CHECKED_BYTES = 1024 * 1024
PASSED, FAILED, SKIPPED = "passed", "failed", "skipped"


def _digest(lines: list[str]) -> tuple[str, int]:
    data = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
    return "sha256:" + hashlib.sha256(data).hexdigest(), len(data)


def _syntax(path: str, source: str) -> tuple[str, str, str | None]:
    suffix = path.rsplit(".", 1)[-1].lower() if "." in path.rsplit("/", 1)[-1] else ""
    if suffix == "py":
        try:
            ast.parse(source, filename=path)
        except SyntaxError as exc:
            return "python_syntax", FAILED, f"строка {exc.lineno}: {exc.msg}"  # без текста строки: он может содержать секрет
        except (ValueError, RecursionError, MemoryError) as exc:
            return "python_syntax", FAILED, type(exc).__name__
        return "python_syntax", PASSED, None
    if suffix == "json":
        try:
            json.loads(source)
        except json.JSONDecodeError as exc:
            return "json_syntax", FAILED, f"строка {exc.lineno}: {exc.msg}"
        except (ValueError, RecursionError) as exc:
            return "json_syntax", FAILED, type(exc).__name__
        return "json_syntax", PASSED, None
    return "none", SKIPPED, "тип файла без статической проверки"


def run_checks(diff: str, base_label: str, seeds_root: Path | None) -> list[dict[str, Any]]:
    """Результат по каждому файлу патча: `{path, check, result, detail, digest, bytes}`. Пусто, если патч не ложится на заготовку."""
    files = patch_check.patched_files(diff, base_label, seeds_root)
    if files is None:
        return []
    report = []
    for item in files:
        if item["lines"] is None:
            report.append({"path": item["path"], "check": "none", "result": SKIPPED, "detail": "файл удаляется", "digest": None, "bytes": 0})
            continue
        digest, size = _digest(item["lines"])
        if size > MAX_CHECKED_BYTES:
            check, result, detail = "none", SKIPPED, "результат больше предела проверки"
        else:
            check, result, detail = _syntax(item["path"], "\n".join(item["lines"]) + "\n")
        report.append({"path": item["path"], "check": check, "result": result, "detail": detail, "digest": digest, "bytes": size})
    return report


def failed(report: list[dict[str, Any]]) -> list[str]:
    return [item["path"] for item in report if item["result"] == FAILED]
