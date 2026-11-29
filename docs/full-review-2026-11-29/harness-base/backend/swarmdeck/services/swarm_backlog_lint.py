"""Единый контракт бэклога для всех роёв: схема v2, lint и каноническая нормализация.

Модуль — общий источник правды для контроллеров main, harness и game. Он делает три вещи:

1. ``lint_document`` / ``lint_file`` — проверяют контракт и делят находки на ``error``
   (контроллер обязан отказаться стартовать, exit 2) и ``warning`` (поле восстанавливается
   нормализацией). Одно предупреждение на пакет: в нём перечислены все просаживаемые поля.
2. ``normalize_document`` — пишет каноническую копию: схема v2, дефолты phase/priority/
   autonomy/gate, verification из legacy-``tests``, outcome из legacy-``goal``.
3. ``is_live_backlog_path`` / ``assert_writable_backlog_path`` / ``backup_backlog`` —
   path-guard и резервная копия. Ни unit-тест, ни ``__main__`` не могут перезаписать
   живой бэклог; перед любой записью контроллер обязан сделать ``.bak``.

Запуск::

    python3 -m swarmdeck.services.swarm_backlog_lint /tmp/backlog.copy.json
    python3 -m swarmdeck.services.swarm_backlog_lint /srv/harness-autopilot/backlog.json --normalize

Коды возврата: 0 — валидно (warning допустимы), 1 — ошибка ввода/path-guard,
2 — нарушение контракта (error), при ``--normalize`` — и ошибка нормализации.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 2
SCHEMA_REVISION = "backlog-v2-2026-11-28"

REQUIRED_FIELDS: tuple[str, ...] = ("id", "title", "zone", "role", "acceptance", "verification")
DEFAULTED_FIELDS: dict[str, Any] = {
    "phase": "P3",
    "priority": "P2",
    "autonomy": "auto",
    "gate": "none",
}
ALLOWED_PHASE = frozenset({"P0", "P1", "P2", "P3", "P4"})
ALLOWED_PRIORITY = frozenset({"P0", "P1", "P2", "P3", "P4"})
ALLOWED_AUTONOMY = frozenset({"auto", "owner_gate", "blocked"})
ALLOWED_GATE = frozenset({"none", "before", "after"})
PHASE_ORDER = {name: index for index, name in enumerate(("P0", "P1", "P2", "P3", "P4"))}

# Канонический порядок полей пакета: обязательные -> дефолтуемые -> связи -> остальное.
CANONICAL_ORDER: tuple[str, ...] = (
    "id", "title", "zone", "role", "outcome", "scope", "acceptance", "verification",
    "phase", "priority", "autonomy", "gate", "depends_on", "prompt", "tests",
    "repair_context", "goal", "spec", "parallel", "size", "window_utc",
    "budget_usd", "requires", "max_fix_cycles",
)

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
# «Проверка команд»: в verification запрещены деструктивные/самовыполняющиеся конструкции.
_FORBIDDEN_COMMAND = (
    re.compile(r"(?:^|[;&|]\s*)rm\s+-[a-zA-Z]*[rf][a-zA-Z]*\s+(?:/|\*|~)(?:\s|$)"),
    re.compile(r"\bmkfs(?:\.\w+)?\b"),
    re.compile(r"\bdd\s+if=.*\bof=/dev/"),
    re.compile(r"(?:curl|wget)\b[^\n|]*\|\s*(?:ba)?sh\b"),
    re.compile(r":\s*\(\s*\)\s*\{"),
    re.compile(r"\bchmod\s+(?:-R|recursive)\s+0{0,2}777\s+/"),
)

# Абсолютные пути живых бэклогов. path-guard запрещает писать в них из CLI и тестов.
LIVE_BACKLOG_FILES: tuple[Path, ...] = (
    Path("/srv/harness-autopilot/backlog.json"),
    Path("/srv/swarmdeck/data/autopilot-swarm/backlog.json"),
    Path("/srv/game-autopilot/backlog.json"),
    Path("/opt/harness-autopilot/backlog.json"),
    Path("/opt/swarm-autopilot/backlog.json"),
    Path("/opt/game-autopilot/backlog.json"),
)
LIVE_BACKLOG_BASES: tuple[Path, ...] = tuple(item.parent for item in LIVE_BACKLOG_FILES)


class BacklogError(ValueError):
    """Нарушение контракта; у ошибки всегда есть ``field`` для причины отказа."""


class PathGuardError(ValueError):
    """Попытка записать в живой бэклог через CLI/тест."""


@dataclass(frozen=True)
class Issue:
    severity: str
    field: str
    message: str
    package_id: str | None = None
    fields: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "field": self.field,
            "message": self.message,
            "package_id": self.package_id,
            "fields": list(self.fields),
        }

    def render(self) -> str:
        target = f"[{self.package_id}] " if self.package_id else ""
        return f"{target}{self.field}: {self.message}"


@dataclass
class LintReport:
    path: str
    document: dict[str, Any]
    errors: list[Issue] = field(default_factory=list)
    warnings: list[Issue] = field(default_factory=list)
    notes: list[Issue] = field(default_factory=list)
    normalized: dict[str, Any] | None = None
    backup_path: str | None = None
    output_path: str | None = None

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def error_count(self) -> int:
        return len(self.errors)

    @property
    def warning_count(self) -> int:
        return len(self.warnings)

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "schema_version": self.document.get("schema_version"),
            "expected_schema_version": SCHEMA_VERSION,
            "revision": SCHEMA_REVISION,
            "packages": len(self.document.get("packages", [])) if isinstance(self.document.get("packages"), list) else 0,
            "ok": self.ok,
            "errors": [item.as_dict() for item in self.errors],
            "warnings": [item.as_dict() for item in self.warnings],
            "notes": [item.as_dict() for item in self.notes],
            "backup_path": self.backup_path,
            "output_path": self.output_path,
            "verdict": "PASS" if self.ok else "FAIL",
        }

    def render(self) -> str:
        version = self.document.get("schema_version", "MISSING")
        lines = [
            f"BACKLOG LINT {self.path}",
            f"schema_version: {version} (expected {SCHEMA_VERSION})",
            f"revision: {SCHEMA_REVISION}",
            f"packages: {self.as_dict()['packages']}",
            f"ERRORS: {self.error_count}",
        ]
        lines.extend(f"  E {item.render()}" for item in self.errors)
        lines.append(f"WARNINGS: {self.warning_count}")
        lines.extend(f"  W {item.render()}" for item in self.warnings)
        lines.append(f"NOTES: {len(self.notes)}")
        lines.extend(f"  I {item.render()}" for item in self.notes)
        if self.backup_path:
            lines.append(f"BACKUP: {self.backup_path}")
        if self.output_path:
            lines.append(f"OUTPUT: {self.output_path}")
        lines.append(f"VERDICT: {'PASS' if self.ok else 'FAIL'}")
        return "\n".join(lines)


def _now() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def _is_text_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)


def valid_id(value: object) -> bool:
    return isinstance(value, str) and _ID_RE.fullmatch(value) is not None


def forbidden_command(item: object) -> str | None:
    """Вернуть причину, если элемент verification содержит запрещённую команду."""
    command = item.get("command") if isinstance(item, Mapping) else item
    if not isinstance(command, str):
        return "команда должна быть строкой"
    if "\x00" in command:
        return "NUL в команде"
    for pattern in _FORBIDDEN_COMMAND:
        if pattern.search(command):
            return f"запрещённая конструкция: {pattern.pattern}"
    return None


def stale_dependencies(document: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Пары (пакет, зависимость) для id, которых больше нет в бэклоге."""
    packages = document.get("packages")
    if not isinstance(packages, list):
        return []
    known = {item.get("id") for item in packages if isinstance(item, Mapping) and valid_id(item.get("id"))}
    result: list[tuple[str, str]] = []
    for item in packages:
        if not isinstance(item, Mapping) or not valid_id(item.get("id")):
            continue
        deps = item.get("depends_on")
        if not isinstance(deps, list):
            continue
        for dep in deps:
            if isinstance(dep, str) and dep not in known:
                result.append((item["id"], dep))
    return result


def _check_verification(items: object, package_id: str, field_name: str, errors: list[Issue]) -> None:
    if not isinstance(items, list) or not items:
        errors.append(Issue("error", field_name, "нужен непустой список проверок", package_id))
        return
    for index, item in enumerate(items):
        reason = forbidden_command(item)
        if reason is not None:
            errors.append(Issue("error", f"{field_name}[{index}]", reason, package_id))


def _check_default(field_name: str, value: object, package_id: str, errors: list[Issue]) -> None:
    allowed = {
        "phase": ALLOWED_PHASE,
        "priority": ALLOWED_PRIORITY,
        "autonomy": ALLOWED_AUTONOMY,
        "gate": ALLOWED_GATE,
    }[field_name]
    if value not in allowed:
        errors.append(Issue("error", field_name, f"ожидалось одно из {sorted(allowed)}", package_id))


def lint_document(document: object, *, source: str = "<memory>") -> LintReport:
    """Проверить документ бэклога, не изменяя его."""
    if not isinstance(document, Mapping):
        raise BacklogError("backlog: нужен JSON-объект")
    report = LintReport(path=source, document=dict(document))
    errors, warnings, notes = report.errors, report.warnings, report.notes

    version = document.get("schema_version")
    if version is None:
        notes.append(Issue("info", "schema_version", "поле отсутствует; нормализация проставит 2"))
    elif type(version) is not int or version != SCHEMA_VERSION:
        errors.append(Issue("error", "schema_version", f"ожидалось {SCHEMA_VERSION}, получено {version!r}"))

    packages = document.get("packages")
    if not isinstance(packages, list) or not packages:
        errors.append(Issue("error", "packages", "нужен непустой список пакетов"))
        return report

    ids: set[str] = set()
    for index, item in enumerate(packages):
        where = f"packages[{index}]"
        if not isinstance(item, Mapping):
            errors.append(Issue("error", where, "пакет должен быть объектом"))
            continue
        pid = str(item.get("id") or where)
        if not valid_id(item.get("id")):
            errors.append(Issue("error", f"{where}.id", f"недопустимый id {item.get('id')!r}", pid))
        elif item["id"] in ids:
            errors.append(Issue("error", "id", f"повторяющийся id {item['id']}", pid))
        else:
            ids.add(item["id"])

        for name in ("title", "zone", "role"):
            value = item.get(name)
            if not isinstance(value, str) or not value.strip():
                errors.append(Issue("error", name, "нужна непустая строка", pid))
        acceptance = item.get("acceptance")
        if not _is_text_list(acceptance):
            errors.append(Issue("error", "acceptance", "нужен список непустых строк", pid))

        verification = item.get("verification")
        if verification is None:
            if item.get("tests") is None:
                errors.append(Issue("error", "verification", "нет verification и legacy-tests для восстановления", pid))
            else:
                notes.append(Issue("info", "verification", "восстановится из legacy-``tests`` при нормализации", pid))
        else:
            _check_verification(verification, pid, "verification", errors)

        missing_defaults = tuple(name for name in ("phase", "priority", "autonomy") if name not in item)
        for name in ("phase", "priority", "autonomy", "gate"):
            if name in item:
                _check_default(name, item[name], pid, errors)
        autonomy = item.get("autonomy", DEFAULTED_FIELDS["autonomy"])
        gate = item.get("gate", DEFAULTED_FIELDS["gate"])
        if autonomy in {"owner_gate", "blocked"} and gate != "before":
            errors.append(Issue("error", "gate", f"{autonomy} требует gate=before", pid))
        if gate == "after" and autonomy not in ALLOWED_AUTONOMY:
            errors.append(Issue("error", "autonomy", "gate=after требует допустимую autonomy", pid))

        deps = item.get("depends_on", [])
        if not isinstance(deps, list) or any(not isinstance(dep, str) or not dep.strip() for dep in deps):
            errors.append(Issue("error", "depends_on", "нужен список непустых строк", pid))
        elif item.get("id") in deps:
            errors.append(Issue("error", "depends_on", "зависимость от себя", pid))

        # Одно предупреждение на пакет: все просаживаемые поля перечислены в fields.
        if missing_defaults:
            warnings.append(Issue(
                "warning", ",".join(missing_defaults),
                "legacy-схема; нормализация проставит дефолты " + ", ".join(missing_defaults),
                pid, missing_defaults,
            ))

    known = {item["id"] for item in packages if isinstance(item, Mapping) and valid_id(item.get("id"))}
    stale = stale_dependencies(document)
    if stale:
        notes.append(Issue(
            "info", "depends_on",
            "ссылки на завершённые/удалённые пакеты удаляются нормализацией: " + ", ".join(
                f"{pid}→{dep}" for pid, dep in stale
            ),
        ))

    # Цикл ищется по вычищенному графу: устаревшие ссылки не должны создавать ложный цикл.
    remaining = {
        item["id"]: {dep for dep in item.get("depends_on", []) if dep in known}
        for item in packages
        if isinstance(item, Mapping) and valid_id(item.get("id"))
    }
    while remaining:
        ready = [key for key, deps in remaining.items() if not deps]
        if not ready:
            cycle = sorted(remaining)[:8]
            errors.append(Issue("error", "depends_on", "цикл в depends_on: " + ", ".join(cycle)))
            break
        for key in ready:
            del remaining[key]
        for deps in remaining.values():
            deps.difference_update(ready)

    return report


def lint_file(path: str | Path, *, source: str | None = None) -> LintReport:
    """Прочитать и проверить файл; повреждённый JSON — BacklogError с полем."""
    target = Path(path)
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise BacklogError(f"backlog: не прочитать {target}: {exc}") from exc
    try:
        document = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise BacklogError(f"backlog: невалидный JSON в {target}: {exc}") from exc
    return lint_document(document, source=source or str(target))


def normalize_document(document: Mapping[str, Any]) -> dict[str, Any]:
    """Вернуть каноническую копию схемы v2. Invalid-документ не нормализуется."""
    report = lint_document(document)
    if report.errors:
        first = report.errors[0]
        location = f"{first.package_id}.{first.field}" if first.package_id else first.field
        raise BacklogError(f"{location}: {first.message}")
    result = copy.deepcopy(dict(document))
    result["schema_version"] = SCHEMA_VERSION
    stale = stale_dependencies(document)
    for item in result["packages"]:
        if not valid_id(item.get("id")):
            continue
        doomed = {dep for pid, dep in stale if pid == item["id"]}
        if doomed and isinstance(item.get("depends_on"), list):
            item["depends_on"] = [dep for dep in item["depends_on"] if dep not in doomed]
        for name, default in DEFAULTED_FIELDS.items():
            item.setdefault(name, default)
        item.setdefault("depends_on", [])
        if "verification" not in item:
            item["verification"] = list(item.get("tests") or [])
        if "outcome" not in item:
            item["outcome"] = str(item.get("goal") or item.get("title") or "").strip()
        if "scope" not in item:
            explicit = item.get("files")
            if isinstance(explicit, list) and explicit:
                item["scope"] = list(explicit)
            elif item.get("tests"):
                item["scope"] = list(item["tests"])
            else:
                item["scope"] = [str(item.get("zone") or "harness")]
        ordered: dict[str, Any] = {}
        for name in CANONICAL_ORDER:
            if name in item:
                ordered[name] = item[name]
        for name in sorted(item):
            ordered.setdefault(name, item[name])
        item.clear()
        item.update(ordered)
    return result


def is_live_backlog_path(path: str | Path) -> bool:
    """True, если путь указывает на живой бэклог любого из трёх роёв."""
    try:
        resolved = Path(path).resolve()
    except OSError:
        return False
    if resolved in {item.resolve() for item in LIVE_BACKLOG_FILES}:
        return True
    if resolved.name != "backlog.json":
        return False
    return any(_within(resolved, base) for base in LIVE_BACKLOG_BASES)


def _within(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base.resolve())
        return True
    except ValueError:
        return False


def assert_writable_backlog_path(path: str | Path) -> Path:
    """Path-guard: отказать на живой бэклог; вернуть безопасный абсолютный путь."""
    target = Path(path)
    if is_live_backlog_path(target):
        raise PathGuardError(f"запись в живой бэклог запрещена: {target}")
    return target.resolve()


def backup_backlog(path: str | Path, *, stamp: str | None = None) -> Path:
    """Сделать ``.bak-<UTC>`` копию перед любой записью; вернуть путь копии."""
    target = Path(path)
    # Первая запись ещё не имеет содержимого — всё равно оставляем маркер .bak.
    data = target.read_bytes() if target.exists() else b""
    backup = target.with_name(f"{target.name}.bak-{stamp or _now()}")
    with backup.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return backup


def commit_backlog(
    path: str | Path,
    document: Mapping[str, Any],
    *,
    allow_live: bool = False,
) -> tuple[Path, Path]:
    """Запись в собственный бэклог контроллера: ВСЕГДА ``.bak`` перед записью.

    ``allow_live=True`` — явное согласие контроллера писать в свой живой файл; CLI и
    unit-тесты этого флага не используют и потому ограничены path-guard'ом.
    """
    target = Path(path)
    if is_live_backlog_path(target) and not allow_live:
        raise PathGuardError(f"запись в живой бэклог запрещена: {target}")
    backup = backup_backlog(target)
    written = write_backlog(target, document)
    return written, backup


def write_backlog(path: str | Path, document: Mapping[str, Any]) -> Path:
    """Атомарная запись документа в уже проверенный path-guard'ом путь."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(document, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
    fd, temporary = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return target


def normalize_to_file(
    path: str | Path,
    output: str | Path | None = None,
    *,
    backup: bool = True,
    overwrite: bool = False,
) -> LintReport:
    """Проверить, нормализовать и записать каноническую копию в безопасный путь."""
    report = lint_file(path)
    target = Path(output) if output is not None else Path(path).with_name(
        Path(path).stem + ".normalized.json"
    )
    checked = assert_writable_backlog_path(target)
    if checked.exists() and not overwrite:
        raise PathGuardError(f"выходной файл уже существует: {checked} (используйте --overwrite)")
    normalized = normalize_document(report.document)
    if backup and checked.exists():
        report.backup_path = str(backup_backlog(checked))
    write_backlog(checked, normalized)
    report.normalized = normalized
    report.output_path = str(checked)
    return report


def validate_for_controller(document: Mapping[str, Any]) -> dict[str, Any]:
    """Гейт контроллера: вернуть v2-документ или BacklogError с полем причины."""
    return normalize_document(document)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="swarm_backlog_lint", description="Lint бэклога роя (схема v2)")
    parser.add_argument("path", help="путь к backlog.json")
    parser.add_argument("--normalize", action="store_true", help="записать каноническую копию")
    parser.add_argument("-o", "--output", help="путь копии при --normalize")
    parser.add_argument("--overwrite", action="store_true", help="разрешить перезапись существующей копии")
    parser.add_argument("--json", action="store_true", help="выдать отчёт в JSON")
    parser.add_argument("--fail-on-warning", action="store_true", help="считать предупреждения ошибкой")
    args = parser.parse_args(argv)

    try:
        if args.normalize:
            report = normalize_to_file(args.path, args.output, overwrite=args.overwrite)
        else:
            report = lint_file(args.path)
    except BacklogError as exc:
        payload = {"path": args.path, "verdict": "FAIL", "error": str(exc)}
        print(json.dumps(payload, ensure_ascii=False, indent=2) if args.json else f"BACKLOG LINT FAIL {args.path}\n  E {exc}")
        return 2
    except PathGuardError as exc:
        payload = {"path": args.path, "verdict": "BLOCKED", "error": str(exc)}
        print(json.dumps(payload, ensure_ascii=False, indent=2) if args.json else f"BACKLOG LINT BLOCKED {args.path}\n  E {exc}")
        return 1

    print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2) if args.json else report.render())
    if report.errors:
        return 2
    if args.fail_on_warning and report.warnings:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
