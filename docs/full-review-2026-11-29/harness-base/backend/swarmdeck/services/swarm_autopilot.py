"""Общий контракт/main-контроллер автопилота: гейт бэклога перед любым dispatch.

Рой main и подключённые к нему harness/game используют единый источник правды —
``swarm_backlog_lint``. Прежде чем контроллер тронет state, backlog проходит lint:

* ``error``  → ``GateResult.ok=False``, причина содержит поле, ``exit 2``, state не читается
  и не пишется (иначе повторится инцидент 26.11: пакет ``T`` → 115 пустых dispatch);
* ``warning``/отсутствие ``schema_version`` → контроллер делает ``.bak`` и пишет
  каноническую копию схемы v2 тем же атомарным записывателем.

Планирование (``plan``) — чистая функция: готовые пакеты считаются по зависимостям и
текущему state. БД и внешние вызовы здесь не используются — их выполняет вызывающий
контроллер уже после успешного гейта.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from swarmdeck.services import swarm_backlog_lint as lint

SCHEMA_VERSION = lint.SCHEMA_VERSION
BacklogError = lint.BacklogError
PathGuardError = lint.PathGuardError

_TERMINAL = frozenset({"done", "failed", "cancelled", "canceled"})
_ACTIVE = frozenset({"running", "review", "fixing", "starting"})


@dataclass(frozen=True)
class Package:
    id: str
    title: str
    zone: str
    role: str
    acceptance: tuple[str, ...]
    verification: tuple[str, ...]
    scope: tuple[str, ...]
    outcome: str
    phase: str
    priority: str
    autonomy: str
    gate: str
    depends_on: tuple[str, ...]

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Package:
        return cls(
            id=str(raw["id"]),
            title=str(raw["title"]),
            zone=str(raw["zone"]),
            role=str(raw["role"]),
            acceptance=tuple(str(x) for x in raw.get("acceptance", [])),
            verification=tuple(
                str(x.get("command") if isinstance(x, Mapping) else x) for x in raw.get("verification", [])
            ),
            scope=tuple(str(x) for x in raw.get("scope", [])),
            outcome=str(raw.get("outcome") or raw.get("title") or ""),
            phase=str(raw.get("phase", lint.DEFAULTED_FIELDS["phase"])),
            priority=str(raw.get("priority", lint.DEFAULTED_FIELDS["priority"])),
            autonomy=str(raw.get("autonomy", lint.DEFAULTED_FIELDS["autonomy"])),
            gate=str(raw.get("gate", lint.DEFAULTED_FIELDS["gate"])),
            depends_on=tuple(str(x) for x in raw.get("depends_on", [])),
        )


@dataclass
class State:
    packages: dict[str, dict[str, Any]] = field(default_factory=dict)
    updated_at: str = ""

    @classmethod
    def read(cls, path: str | Path | None) -> State:
        if path is None or not Path(path).is_file():
            return cls()
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise BacklogError("state: нужен JSON-объект")
        packages = raw.get("packages", {})
        if not isinstance(packages, Mapping):
            raise BacklogError("state.packages")
        return cls(packages=dict(packages), updated_at=str(raw.get("updated_at") or ""))


@dataclass
class GateResult:
    ok: bool
    packages: tuple[Package, ...] = ()
    warnings: int = 0
    error_field: str | None = None
    error_message: str | None = None
    backup_path: str | None = None
    normalized_path: str | None = None

    @property
    def reason(self) -> str:
        return f"{self.error_field}: {self.error_message}" if self.error_field else ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "schema_version": SCHEMA_VERSION,
            "packages": len(self.packages),
            "warnings": self.warnings,
            "error_field": self.error_field,
            "error_message": self.error_message,
            "backup_path": self.backup_path,
            "normalized_path": self.normalized_path,
        }


def validate_backlog(raw: Mapping[str, Any]) -> tuple[Package, ...]:
    """Проверить документ через lint и вернуть пакеты v2; ошибка — с именем поля."""
    normalized = lint.validate_for_controller(raw)
    return tuple(Package.from_dict(item) for item in normalized["packages"])


def load_backlog(path: str | Path) -> tuple[Package, ...]:
    report = lint.lint_file(path)
    normalized = lint.normalize_document(report.document)
    return tuple(Package.from_dict(item) for item in normalized["packages"])


def gate_backlog(
    path: str | Path,
    state_path: str | Path | None = None,
    *,
    commit: bool = False,
) -> GateResult:
    """Гейт старта контроллера.

    При ``error`` возвращается отказ с полем, а ``state_path`` вообще не читается —
    значит state гарантированно не тронут. При ``commit`` перед записью всегда создаётся
    ``.bak``; запись идёт в тот же путь контроллера (``allow_live=True``), но только здесь,
    а не из CLI/unit-теста.
    """
    try:
        report = lint.lint_file(path)
    except BacklogError as exc:
        return GateResult(ok=False, error_field="backlog", error_message=str(exc))

    if report.errors:
        first = report.errors[0]
        location = f"{first.package_id}.{first.field}" if first.package_id else first.field
        return GateResult(ok=False, warnings=report.warning_count, error_field=location, error_message=first.message)

    document = lint.normalize_document(report.document)
    packages = tuple(Package.from_dict(item) for item in document["packages"])
    result = GateResult(ok=True, packages=packages, warnings=report.warning_count)

    if commit and (report.warnings or report.document.get("schema_version") != SCHEMA_VERSION):
        try:
            written, backup = lint.commit_backlog(path, document, allow_live=True)
        except (PathGuardError, OSError) as exc:
            return GateResult(ok=False, error_field="backlog", error_message=f"commit: {exc}", warnings=report.warning_count)
        result.backup_path = str(backup)
        result.normalized_path = str(written)

    if state_path is not None:
        State.read(state_path)  # только после успешного гейта; ошибка state — тоже отказ.
    return result


def plan(
    packages: Sequence[Package],
    state: State,
    *,
    max_parallel: int = 1,
) -> tuple[str, ...]:
    """Готовые к dispatch id: зависимости закрыты, пакет не активен и не терминален."""
    if max_parallel < 1:
        raise ValueError("max_parallel")
    ready: list[str] = []
    for pkg in packages:
        current = state.packages.get(pkg.id, {})
        status = str(current.get("status") or "pending")
        if status in _ACTIVE or status in _TERMINAL:
            continue
        if pkg.autonomy == "blocked":
            continue
        if all(str(state.packages.get(dep, {}).get("status") or "") in _TERMINAL for dep in pkg.depends_on):
            ready.append(pkg.id)
    return tuple(ready[:max_parallel])


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="swarm_autopilot", description="Main-рой: гейт бэклога и план dispatch")
    parser.add_argument("--backlog", required=True)
    parser.add_argument("--state")
    parser.add_argument("--commit", action="store_true", help="нормализовать с .bak перед стартом")
    parser.add_argument("--plan", action="store_true", help="вывести готовые id")
    parser.add_argument("--max-parallel", type=int, default=1)
    args = parser.parse_args(argv)

    gate = gate_backlog(args.backlog, args.state, commit=args.commit)
    if not gate.ok:
        print(json.dumps({"verdict": "FAIL", "exit": 2, **gate.as_dict()}, ensure_ascii=False, indent=2))
        return 2
    payload: dict[str, Any] = {"verdict": "PASS", "exit": 0, **gate.as_dict()}
    if args.plan:
        state = State.read(args.state)
        payload["ready"] = list(plan(gate.packages, state, max_parallel=args.max_parallel))
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
