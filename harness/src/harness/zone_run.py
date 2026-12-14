"""F-01: волновой runner зон — изоляция worktree, последовательный merge, изоляция падений.

Модуль связывает готовый ``zone_plan.ZonePlan`` с ``ChildManager.spawn_zone``:

* каждая зона получает собственный worktree и ветку ``zones/<run_id>/<zone_id>`` от
  одного ``base_sha`` (4.3.6);
* harness, а не ребёнок, делает детерминированный коммит грязного worktree (4.3.7);
* батчи волны идут параллельно (2–3), merge — последовательно в отдельном
  integration-worktree с проверкой владения и проверками после merge (4.3.8);
* падение одной зоны не отменяет остальные, зависимые зоны получают ``skipped`` (4.3.9);
* ``zones.json`` и ``PLAN-RUN.md`` пишутся без тел файлов и с ``redact`` (4.3.12).

A20: единственные бюджеты зоны — ``zone_steps`` и ``zone_seconds``; ``tokens``,
``max_kb`` и ``context_kb`` отвергаются до запуска.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import shlex
import subprocess
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .atomic_write import atomic_write_text
from .children import ChildManager, ChildReport
from .zone_worktree import plan_zone_worktree
from .port import ToolError
from .safety import redact
from .zone_merge import CheckOutcome, ZoneMergeError, evaluate_merge, plan_merge
from .zone_plan import Zone, ZonePlan

PARALLEL_MIN = 2
PARALLEL_MAX = 3
MAX_ZONES_MIN = 1
MAX_ZONES_MAX = 32
ZONE_STEPS_MIN = 1
ZONE_STEPS_MAX = 500
ZONE_SECONDS_MIN = 60.0
ZONE_SECONDS_MAX = 86400.0
CHECK_TIMEOUT_MIN = 1.0
CHECK_TIMEOUT_MAX = 3600.0
GUARD_CHECKS_MAX = 8
_GUARD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_GIT_TIMEOUT_S = 120.0

PLAN_SPLIT_KEYS = frozenset({
    "enabled", "parallel", "max_zones", "zone_steps", "zone_seconds",
    "check_timeout_s", "keep_worktrees", "guard_checks", "base_clean_required",
})
# A20: входных бюджетов по токенам/КБ нет; строгий разбор отвергает их до запуска.
FORBIDDEN_KEYS = frozenset({"tokens", "max_kb", "context_kb"})
ZONE_STATUSES = frozenset({
    "planned", "running", "completed", "failed", "rejected", "merged", "skipped", "cancelled",
})
RUN_STATUSES = frozenset({"planned", "running", "completed", "partial", "failed", "cancelled"})

Observer = Callable[[str, dict[str, Any]], None]


class PlanSplitConfigError(ValueError):
    """Строгий конфиг ``[plan_split]``: короткий код и причина, без эха сырых значений."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)

    def __str__(self) -> str:
        return f"{self.code}: {super().__str__()}"


class ZoneRunError(ValueError):
    """Отказ runner'а до/во время волн: ``base_dirty``, ``parallel_mismatch`` и т. п."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)

    def __str__(self) -> str:
        return f"{self.code}: {super().__str__()}"


def _is_number(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _config_mapping(raw: object) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if is_dataclass(raw) and not isinstance(raw, type):
        return {item.name: getattr(raw, item.name) for item in fields(raw)}
    data = getattr(raw, "__dict__", None)
    if isinstance(data, dict):
        return {key: value for key, value in data.items() if not key.startswith("_")}
    return {key: getattr(raw, key) for key in PLAN_SPLIT_KEYS if hasattr(raw, key)}


@dataclass(frozen=True)
class PlanSplitConfig:
    """Разобранный ``[plan_split]``; ``off`` сохраняется как строка, не как «мягкий ориентир»."""

    enabled: bool = False
    parallel: int = 3
    max_zones: int = 12
    zone_steps: int | str = 60
    zone_seconds: float | str = 1800.0
    check_timeout_s: float = 600.0
    keep_worktrees: bool = False
    guard_checks: tuple[str, ...] = ("guards",)
    base_clean_required: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "parallel": self.parallel,
            "zone_steps": self.zone_steps,
            "zone_seconds": self.zone_seconds,
            "max_zones": self.max_zones,
            "check_timeout_s": self.check_timeout_s,
            "keep_worktrees": self.keep_worktrees,
            "guard_checks": list(self.guard_checks),
            "base_clean_required": self.base_clean_required,
        }


def parse_plan_split_config(raw: object = None) -> PlanSplitConfig:
    """Принять dict или объект конфига; неизвестные и токен-ключи — отказ."""
    if raw is None:
        return PlanSplitConfig()
    data = _config_mapping(raw)
    forbidden = sorted(FORBIDDEN_KEYS & set(data))
    if forbidden:
        raise PlanSplitConfigError(
            "token_budgets_forbidden",
            f"A20: бюджеты по токенам/КБ запрещены: {', '.join(forbidden)}",
        )
    unknown = sorted(set(data) - PLAN_SPLIT_KEYS)
    if unknown:
        raise PlanSplitConfigError("unknown_key", f"неизвестные ключи [plan_split]: {', '.join(unknown)}")

    def boolean(name: str, default: bool) -> bool:
        value = data.get(name, default)
        if not isinstance(value, bool):
            raise PlanSplitConfigError(f"invalid_{name}", f"{name} должен быть булевым")
        return value

    parallel = data.get("parallel", 3)
    if isinstance(parallel, bool) or not isinstance(parallel, int) or not PARALLEL_MIN <= parallel <= PARALLEL_MAX:
        raise PlanSplitConfigError("invalid_parallel", f"parallel должен быть целым {PARALLEL_MIN}–{PARALLEL_MAX}")
    max_zones = data.get("max_zones", 12)
    if isinstance(max_zones, bool) or not isinstance(max_zones, int) or not MAX_ZONES_MIN <= max_zones <= MAX_ZONES_MAX:
        raise PlanSplitConfigError("invalid_max_zones", f"max_zones должен быть целым {MAX_ZONES_MIN}–{MAX_ZONES_MAX}")
    zone_steps = data.get("zone_steps", 60)
    if zone_steps != "off":
        if isinstance(zone_steps, bool) or not isinstance(zone_steps, int) \
                or not ZONE_STEPS_MIN <= zone_steps <= ZONE_STEPS_MAX:
            raise PlanSplitConfigError(
                "invalid_zone_steps", f"zone_steps должен быть целым {ZONE_STEPS_MIN}–{ZONE_STEPS_MAX} или off"
            )
    zone_seconds = data.get("zone_seconds", 1800.0)
    if zone_seconds != "off":
        if not _is_number(zone_seconds) or not ZONE_SECONDS_MIN <= float(zone_seconds) <= ZONE_SECONDS_MAX:
            raise PlanSplitConfigError(
                "invalid_zone_seconds",
                f"zone_seconds должен быть числом {int(ZONE_SECONDS_MIN)}–{int(ZONE_SECONDS_MAX)} или off",
            )
        zone_seconds = float(zone_seconds)
    check_timeout = data.get("check_timeout_s", 600.0)
    if not _is_number(check_timeout) or not CHECK_TIMEOUT_MIN <= float(check_timeout) <= CHECK_TIMEOUT_MAX:
        raise PlanSplitConfigError(
            "invalid_check_timeout_s",
            f"check_timeout_s должен быть числом {int(CHECK_TIMEOUT_MIN)}–{int(CHECK_TIMEOUT_MAX)}",
        )
    raw_guards = data.get("guard_checks", ("guards",))
    if isinstance(raw_guards, str) or not isinstance(raw_guards, (list, tuple)):
        raise PlanSplitConfigError("invalid_guard_checks", "guard_checks должен быть массивом строк")
    guards: list[str] = []
    for item in raw_guards:
        if not isinstance(item, str) or _GUARD_RE.fullmatch(item) is None:
            raise PlanSplitConfigError("invalid_guard_checks", "guard_checks: недопустимый check_id")
        if item not in guards:
            guards.append(item)
    if len(guards) > GUARD_CHECKS_MAX:
        raise PlanSplitConfigError("invalid_guard_checks", f"guard_checks: не более {GUARD_CHECKS_MAX}")
    return PlanSplitConfig(
        enabled=boolean("enabled", False),
        parallel=parallel,
        max_zones=max_zones,
        zone_steps=zone_steps,
        zone_seconds=zone_seconds,
        check_timeout_s=float(check_timeout),
        keep_worktrees=boolean("keep_worktrees", False),
        guard_checks=tuple(guards),
        base_clean_required=boolean("base_clean_required", True),
    )


@dataclass
class ZoneState:
    """Состояние одной зоны в run: статус, ветка/worktree, коммит, проверки и причина."""

    zone: Zone
    status: str = "planned"
    child_id: str | None = None
    branch: str | None = None
    worktree: str | None = None
    brief_sha256: str | None = None
    commit_sha: str | None = None
    changed_files: tuple[str, ...] = ()
    checks: list[dict[str, Any]] = field(default_factory=list)
    acceptance: list[dict[str, Any]] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    reason: str | None = None
    pre_merge_sha: str | None = None
    merge_sha: str | None = None
    report_summary: str = ""
    review_fingerprint: str = ""
    stagnant_cycles: int = 0

    @property
    def reviewFingerprint(self) -> str:
        return self.review_fingerprint

    @property
    def stagnantCycles(self) -> int:
        return self.stagnant_cycles

    def to_dict(self) -> dict[str, Any]:
        data = {
            "id": self.zone.id,
            "title": self.zone.title,
            "wave": self.zone.wave,
            "items": list(self.zone.items),
            "files": list(self.zone.files),
            "role": self.zone.role,
            "brief_sha256": self.brief_sha256,
            "branch": self.branch,
            "worktree": self.worktree,
            "status": self.status,
            "commit_sha": self.commit_sha,
            "changed_files": list(self.changed_files),
            "checks": list(self.checks),
            "acceptance": list(self.acceptance),
            "blockers": list(self.blockers),
            "reason": self.reason,
            "pre_merge_sha": self.pre_merge_sha,
            "merge_sha": self.merge_sha,
        }
        if self.review_fingerprint or self.stagnant_cycles:
            data["review_fingerprint"] = self.review_fingerprint
            data["reviewFingerprint"] = self.review_fingerprint
            data["stagnant_cycles"] = self.stagnant_cycles
            data["stagnantCycles"] = self.stagnant_cycles
        return data


@dataclass(frozen=True)
class ZoneRunResult:
    """Итог run: статус, зоны, пути машинного и человеческого отчётов."""

    run_id: str
    status: str
    base_sha: str
    integration_branch: str
    integration_worktree: str
    zones: tuple[ZoneState, ...]
    zones_json: Path
    plan_md: Path
    report: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return dict(self.report)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _argv(command: str | Sequence[str]) -> tuple[str, ...]:
    if isinstance(command, str):
        parts = shlex.split(command)
    else:
        parts = [str(part) for part in command]
    return tuple(parts)


def _tool_error_code(exc: BaseException) -> str:
    text = str(exc)
    head = text.split(":", 1)[0].strip()
    return head or type(exc).__name__


def _acceptance_entries(payload: object) -> list[dict[str, Any]]:
    if not isinstance(payload, Mapping):
        return []
    raw = payload.get("acceptance")
    if raw is None:
        raw = payload.get("criteria")
    if not isinstance(raw, (list, tuple)):
        return []
    entries: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        criterion_id = item.get("id")
        if not isinstance(criterion_id, str) or not criterion_id:
            continue
        entries.append({
            "id": redact(criterion_id)[:120],
            "status": str(item.get("status", ""))[:40],
        })
    return entries


def _blockers(payload: object) -> list[str]:
    if not isinstance(payload, Mapping):
        return []
    raw = payload.get("blockers")
    if not isinstance(raw, (list, tuple)):
        return []
    return [redact(str(item))[:240] for item in raw if str(item).strip()][:20]


def compute_zone_defect_fingerprint(
    open_ids: Sequence[str],
    blockers: Sequence[str] = (),
    *,
    acceptance: Sequence[Mapping[str, Any]] = (),
) -> str:
    """H08-S07-08: SHA-256 fingerprint of open AcceptanceBoard defects for a zone."""
    norm_open = sorted({str(item).strip() for item in open_ids if str(item).strip()})
    norm_blockers = sorted({str(item).strip() for item in blockers if str(item).strip()})
    open_entries = sorted(
        (
            {
                "id": str(entry.get("id", "")).strip(),
                "status": str(entry.get("status", "")).strip(),
            }
            for entry in acceptance
            if isinstance(entry, Mapping)
            and str(entry.get("id", "")).strip()
            and str(entry.get("status", "")).strip() != "met"
        ),
        key=lambda item: item["id"],
    )
    if not norm_open and not norm_blockers and not open_entries:
        return ""
    payload = json.dumps(
        {
            "open_ids": norm_open,
            "blockers": norm_blockers,
            "acceptance": open_entries,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class ZoneRunner:
    """Волновой запуск зон и последовательный merge в integration-worktree."""

    def __init__(self, manager: ChildManager, *, repo: Path, plan: ZonePlan, zones_dir: Path,
                 base_sha: str | None = None, run_id: str | None = None,
                 config: object = None, checks: Mapping[str, str | Sequence[str]] | None = None,
                 observer: Observer | None = None, worktrees_root: Path | None = None,
                 keep_worktrees: bool | None = None,
                 guard_checks: Sequence[str] | None = None,
                 max_stagnant_cycles: int = 3) -> None:
        self.manager = manager
        self.repo = Path(repo)
        self.plan = plan
        self.zones_dir = Path(zones_dir)
        self.base_sha = base_sha
        self.run_id = run_id
        self.config = parse_plan_split_config(config)
        self.checks: dict[str, str | Sequence[str]] = dict(checks or {})
        self.observer = observer
        self.worktrees_root = Path(worktrees_root) if worktrees_root is not None else self.zones_dir / "worktrees"
        self.keep_worktrees = self.config.keep_worktrees if keep_worktrees is None else bool(keep_worktrees)
        self.guard_checks = tuple(guard_checks) if guard_checks is not None else self.config.guard_checks
        self.max_stagnant_cycles = max(1, int(max_stagnant_cycles))
        self._started_at = _utc_now()
        self._run_id = run_id or ""
        self._integration_path = self.worktrees_root / "integration"
        self._integration_branch = ""
        self._base = ""

    # --- git --------------------------------------------------------------------------------------------
    def _git(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        # Детерминированная identity: merge в integration-worktree создаёт коммит,
        # а на чистом CI-раннере git user.name/email не настроены.
        return subprocess.run(
            ["git", "-c", "user.name=sqwidix", "-c", "user.email=sqwidix@localhost",
             "-C", str(cwd or self.repo), *args],
            capture_output=True, text=True, timeout=_GIT_TIMEOUT_S, check=False,
        )

    def _git_out(self, *args: str, cwd: Path | None = None) -> str:
        result = self._git(*args, cwd=cwd)
        if result.returncode != 0:
            raise ZoneRunError("git_failed", f"git {' '.join(args)} завершился с кодом {result.returncode}")
        return result.stdout.strip()

    # --- события и отчёты -------------------------------------------------------------------------------
    def _emit(self, name: str, payload: dict[str, Any]) -> None:
        if self.observer is None:
            return
        try:
            self.observer(name, payload)
        except Exception:  # noqa: BLE001 — журнал не должен ронять run
            pass

    def _write_outputs(self, states: Mapping[str, ZoneState], status: str) -> tuple[Path, Path, dict[str, Any]]:
        zones = [states[zone.id].to_dict() for zone in self.plan.zones]
        totals = {
            "merged": sum(1 for state in states.values() if state.status == "merged"),
            "failed": sum(1 for state in states.values() if state.status == "failed"),
            "rejected": sum(1 for state in states.values() if state.status == "rejected"),
            "skipped": sum(1 for state in states.values() if state.status == "skipped"),
        }
        report: dict[str, Any] = {
            "schema": 1,
            "run_id": self._run_id,
            "plan_sha256": self.plan.plan_sha256,
            "base_sha": self._base,
            "integration_branch": self._integration_branch,
            "started_at": self._started_at,
            "finished_at": _utc_now(),
            "config": {
                "parallel": self.config.parallel,
                "zone_steps": self.config.zone_steps,
                "zone_seconds": self.config.zone_seconds,
            },
            "status": status,
            "waves": [wave.to_dict() for wave in self.plan.waves],
            "zones": zones,
            "totals": totals,
        }
        self.zones_dir.mkdir(parents=True, exist_ok=True)
        zones_json = self.zones_dir / "zones.json"
        plan_md = self.zones_dir / "PLAN-RUN.md"
        payload = redact(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        atomic_write_text(zones_json, payload, mode=0o600, create_parents=True)
        atomic_write_text(plan_md, redact(self._render_plan_md(report)), mode=0o600, create_parents=True)
        return zones_json, plan_md, report

    def _render_plan_md(self, report: Mapping[str, Any]) -> str:
        totals = report["totals"]
        lines = [
            f"# PLAN-RUN {report['run_id']}",
            "",
            f"- база: `{report['base_sha']}`",
            f"- ветка интеграции: `{report['integration_branch']}`",
            f"- статус: `{report['status']}`",
            f"- merged: {totals['merged']} · failed: {totals['failed']} · "
            f"rejected: {totals['rejected']} · skipped: {totals['skipped']}",
            "",
            "| зона | волна | статус | пункты | коммит | причина |",
            "|---|---|---|---|---|---|",
        ]
        for zone in report["zones"]:
            commit = (zone["commit_sha"] or "—")[:12]
            reason = zone["reason"] or "—"
            lines.append(
                f"| `{zone['id']}` | {zone['wave']} | `{zone['status']}` | "
                f"{', '.join(zone['items'])} | `{commit}` | {reason} |"
            )
        blockers = [
            f"- `{zone['id']}`: {', '.join(zone['blockers'])}"
            for zone in report["zones"] if zone["blockers"]
        ]
        lines.extend(["", "## Открытые блокеры", ""])
        lines.extend(blockers or ["- нет"])
        lines.append("")
        return "\n".join(lines)

    # --- запуск -----------------------------------------------------------------------------------------
    def run(self) -> ZoneRunResult:
        if not isinstance(self.plan, ZonePlan):
            raise ZoneRunError("invalid_plan", "plan должен быть ZonePlan")
        if self.config.parallel != self.plan.parallel:
            raise ZoneRunError(
                "parallel_mismatch",
                f"config.parallel={self.config.parallel} не совпадает с plan.parallel={self.plan.parallel}",
            )
        if len(self.plan.zones) > self.config.max_zones:
            raise ZoneRunError("max_zones", f"зон больше max_zones={self.config.max_zones}")
        missing_checks = sorted({
            check_id for zone in self.plan.zones for check_id in zone.checks
            if check_id not in self.checks
        })
        if missing_checks:
            raise ZoneRunError("check_unavailable", f"нет команд проверок: {', '.join(missing_checks)}")
        if not self.repo.is_dir():
            raise ZoneRunError("repo_missing", "каталог репозитория не найден")
        if self._git("rev-parse", "--git-dir").returncode != 0:
            raise ZoneRunError("not_a_git_repo", "repo не является git-репозиторием")
        self._base = self._resolve_base()
        self._run_id = self.run_id or f"zr-{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{uuid.uuid4().hex[:4]}"
        if _SLUG_RE.fullmatch(self._run_id) is None:
            raise ZoneRunError("invalid_run_id", "run_id должен быть слагом [a-z0-9-]")
        self._integration_branch = f"zones/{self._run_id}/integration"
        self.zones_dir.mkdir(parents=True, exist_ok=True)
        self.worktrees_root.mkdir(parents=True, exist_ok=True)
        self._create_integration()
        states: dict[str, ZoneState] = {zone.id: ZoneState(zone=zone) for zone in self.plan.zones}
        already_merged: list[str] = []
        try:
            for wave in self.plan.waves:
                self._run_wave(wave, states, already_merged)
        finally:
            self._cleanup(states)
        merged = sum(1 for state in states.values() if state.status == "merged")
        if merged == len(states):
            status = "completed"
        elif merged == 0:
            status = "failed"
        else:
            status = "partial"
        zones_json, plan_md, report = self._write_outputs(states, status)
        self._emit("plan.run.finished", {
            "run_id": self._run_id, "status": status, "totals": report["totals"],
            "report": str(zones_json),
        })
        return ZoneRunResult(
            run_id=self._run_id, status=status, base_sha=self._base,
            integration_branch=self._integration_branch,
            integration_worktree=str(self._integration_path),
            zones=tuple(states[zone.id] for zone in self.plan.zones),
            zones_json=zones_json, plan_md=plan_md, report=report,
        )

    def _resolve_base(self) -> str:
        if self.config.base_clean_required:
            status = self._git("status", "--porcelain")
            if status.returncode != 0:
                raise ZoneRunError("git_failed", "git status недоступен")
            if status.stdout.strip():
                raise ZoneRunError("base_dirty", "база грязная: git status --porcelain не пуст")
        target = self.base_sha or "HEAD"
        resolved = self._git("rev-parse", "--verify", f"{target}^{{commit}}")
        if resolved.returncode != 0:
            raise ZoneRunError("base_sha_invalid", "base_sha не разрешается в коммит")
        sha = resolved.stdout.strip()
        if self.base_sha is not None and not (sha.startswith(self.base_sha) or self.base_sha.startswith(sha)):
            raise ZoneRunError("base_sha_mismatch", "base_sha не совпадает с разрешённым коммитом")
        return sha

    def _create_integration(self) -> None:
        exists = self._git("rev-parse", "--verify", "--quiet", f"refs/heads/{self._integration_branch}")
        if exists.returncode == 0:
            raise ZoneRunError("integration_branch_exists", "ветка интеграции уже существует")
        plan = plan_zone_worktree(
            self._base, self._run_id, "integration", self.worktrees_root,
        )
        result = subprocess.run(
            list(plan.commands[0]), cwd=str(self.repo), capture_output=True, text=True,
            timeout=_GIT_TIMEOUT_S, check=False,
        )
        if result.returncode != 0 or not self._integration_path.is_dir():
            raise ZoneRunError("worktree_unavailable", "integration-worktree не создан")

    def _integration_head(self) -> str:
        return self._git_out("rev-parse", "HEAD", cwd=self._integration_path)

    def _run_wave(self, wave: Any, states: dict[str, ZoneState], already_merged: list[str]) -> None:
        zone_ids = [zone_id for batch in wave.batches for zone_id in batch]
        self._emit("plan.wave.started", {"run_id": self._run_id, "wave": wave.index, "zones": zone_ids})
        for batch in wave.batches:
            self._run_batch(list(batch), states, already_merged)
        self._emit("plan.wave.finished", {
            "run_id": self._run_id, "wave": wave.index,
            "statuses": {zone_id: states[zone_id].status for zone_id in zone_ids},
        })

    def _dependencies_ready(self, state: ZoneState, states: Mapping[str, ZoneState]) -> bool:
        for dependency in state.zone.depends:
            target = states.get(dependency)
            if target is None or target.status != "merged":
                return False
        return True

    def _run_batch(self, batch: list[str], states: dict[str, ZoneState],
                   already_merged: list[str]) -> None:
        runnable: list[ZoneState] = []
        for zone_id in batch:
            state = states[zone_id]
            if not self._dependencies_ready(state, states):
                state.status = "skipped"
                state.reason = "dependency_failed"
                self._emit("plan.zone.finished", {
                    "run_id": self._run_id, "zone": zone_id, "status": "skipped",
                    "commit": None, "changed_files": [], "tests": [], "blockers": [],
                    "reason": "dependency_failed",
                })
                continue
            runnable.append(state)
        spawned: list[ZoneState] = []
        for state in runnable:
            try:
                child_id = self.manager.spawn_zone(
                    state.zone.id, state.zone.title, self._brief_for(state),
                    base_sha=self._base, run_id=self._run_id, repo=self.repo,
                    worktrees_root=self.worktrees_root, keep_worktree=self.keep_worktrees,
                    limits=self._zone_limits(), integration_branch=self._integration_branch,
                    items=state.zone.items, files=state.zone.files,
                )
            except ToolError as exc:
                state.status = "failed"
                state.reason = _tool_error_code(exc)
                self._emit("plan.zone.finished", {
                    "run_id": self._run_id, "zone": state.zone.id, "status": "failed",
                    "commit": None, "changed_files": [], "tests": [], "blockers": [],
                    "reason": state.reason,
                })
                continue
            except Exception as exc:  # noqa: BLE001 — падение одной зоны не отменяет батч
                state.status = "failed"
                state.reason = f"spawn_error:{type(exc).__name__}"
                self._emit("plan.zone.finished", {
                    "run_id": self._run_id, "zone": state.zone.id, "status": "failed",
                    "commit": None, "changed_files": [], "tests": [], "blockers": [],
                    "reason": state.reason,
                })
                continue
            state.child_id = child_id
            state.status = "running"
            context_fn = getattr(self.manager, "zone_context", None)
            context = context_fn(child_id) if callable(context_fn) else None
            if context is not None:
                state.branch = context.branch
                state.worktree = context.worktree
                state.brief_sha256 = context.brief_sha256
            self._emit("plan.zone.started", {
                "run_id": self._run_id, "zone": state.zone.id, "branch": state.branch,
                "worktree": state.worktree, "base_sha": self._base, "role": state.zone.role,
                "steps": None if self.config.zone_steps == "off" else self.config.zone_steps,
                "seconds": None if self.config.zone_seconds == "off" else self.config.zone_seconds,
            })
            spawned.append(state)
        if not spawned:
            return
        try:
            reports = self.manager.wait_zones([state.child_id or "" for state in spawned])
        except Exception as exc:  # noqa: BLE001 — падение wait не отменяет остальные зоны
            reports = {}
            for state in spawned:
                state.status = "failed"
                state.reason = f"wait_error:{type(exc).__name__}"
                self._emit("plan.zone.finished", {
                    "run_id": self._run_id, "zone": state.zone.id, "status": "failed",
                    "commit": None, "changed_files": [], "tests": [], "blockers": [],
                    "reason": state.reason,
                })
        for state in spawned:
            if state.status == "failed" and state.reason:
                continue
            self._apply_report(state, reports.get(state.child_id or ""))
        for state in spawned:
            if state.status == "completed":
                self._merge(state, already_merged)

    def _brief_for(self, state: ZoneState) -> str:
        # Бриф уже отрендерен и захеширован B1-P; runner не переписывает его.
        from .zone_plan import BriefContext, brief_sha256, render_brief

        context = BriefContext(
            base_sha=self._base, branch=f"zones/{self._run_id}/{state.zone.id}",
            worktree=str(self.worktrees_root / state.zone.id), run_id=self._run_id,
            checks=self.checks, integration_branch=self._integration_branch,
        )
        text = render_brief(state.zone, self.plan, context)
        state.brief_sha256 = brief_sha256(text)
        return text

    def _zone_limits(self):
        from .limits import Limits

        steps = None if self.config.zone_steps == "off" else int(self.config.zone_steps)
        seconds = None if self.config.zone_seconds == "off" else float(self.config.zone_seconds)
        if steps is None and seconds is None:
            return None
        return Limits(steps=steps, seconds=seconds)

    def _apply_report(self, state: ZoneState, report: ChildReport | None) -> None:
        if report is None:
            state.status = "failed"
            state.reason = "no_report"
            self._emit_finished(state)
            return
        state.commit_sha = report.commit_sha
        state.changed_files = tuple(report.changed_files or ())
        state.branch = report.branch or state.branch
        state.worktree = report.worktree or state.worktree
        state.report_summary = redact(str(report.summary))[:500]
        payload = report.report if isinstance(report.report, Mapping) else {}
        state.acceptance = _acceptance_entries(payload)
        state.blockers = _blockers(payload)
        if report.status != "completed":
            state.status = "failed"
            state.reason = report.reason or report.stop_reason or "failed"
            self._emit_finished(state)
            return
        open_ids = self._open_acceptance(state)
        if open_ids:
            state.status = "rejected"
            state.reason = "acceptance_open"
            state.blockers = list(dict.fromkeys([*state.blockers, *open_ids]))
            stagnation = self.record_zone_review_cycle(state, open_ids, state.blockers)
            self._emit_finished(state)
            self._emit("plan.zone.rejected", {
                "run_id": self._run_id, "zone": state.zone.id, "reason": "acceptance_open",
                "pre_merge_sha": None, "blockers": list(open_ids),
                "review_fingerprint": stagnation["review_fingerprint"],
                "reviewFingerprint": stagnation["reviewFingerprint"],
                "stagnant_cycles": stagnation["stagnant_cycles"],
                "stagnantCycles": stagnation["stagnantCycles"],
            })
            return
        state.status = "completed"
        self._emit_finished(state)

    def record_zone_review_cycle(
        self,
        state: ZoneState,
        open_ids: Sequence[str],
        blockers: Sequence[str] = (),
    ) -> dict[str, Any]:
        """H08-S07-08: Track stagnation by SHA-256 fingerprint of open defects within A20 cycle limit."""
        fp = compute_zone_defect_fingerprint(open_ids, blockers, acceptance=state.acceptance)
        if fp and fp == state.review_fingerprint:
            state.stagnant_cycles += 1
        else:
            state.stagnant_cycles = 0
            state.review_fingerprint = fp
        stagnated = state.stagnant_cycles >= self.max_stagnant_cycles
        if stagnated:
            self._emit("plan.zone.stagnant", {
                "run_id": self._run_id,
                "zone": state.zone.id,
                "review_fingerprint": fp,
                "reviewFingerprint": fp,
                "stagnant_cycles": state.stagnant_cycles,
                "stagnantCycles": state.stagnant_cycles,
            })
        return {
            "review_fingerprint": fp,
            "reviewFingerprint": fp,
            "stagnant_cycles": state.stagnant_cycles,
            "stagnantCycles": state.stagnant_cycles,
            "stagnated": stagnated,
        }

    def _emit_finished(self, state: ZoneState) -> None:
        self._emit("plan.zone.finished", {
            "run_id": self._run_id, "zone": state.zone.id, "status": state.status,
            "commit": state.commit_sha, "changed_files": list(state.changed_files),
            "tests": list(state.checks), "blockers": list(state.blockers),
            "reason": state.reason,
        })

    def _open_acceptance(self, state: ZoneState) -> tuple[str, ...]:
        reported = {entry["id"]: entry["status"] for entry in state.acceptance}
        open_ids: list[str] = []
        for spec in state.zone.acceptance:
            if not spec.required:
                continue
            if reported.get(spec.id) != "met":
                open_ids.append(spec.id)
        return tuple(open_ids)

    def _run_checks(self, zone: Zone) -> list[CheckOutcome]:
        check_ids: list[str] = []
        for check_id in (*zone.checks, *self.guard_checks):
            if check_id not in check_ids:
                check_ids.append(check_id)
        outcomes: list[CheckOutcome] = []
        for check_id in check_ids:
            command = self.checks.get(check_id)
            if command is None:
                outcomes.append(CheckOutcome(check_id, "missing"))
                continue
            argv = _argv(command)
            if not argv:
                outcomes.append(CheckOutcome(check_id, "invalid"))
                continue
            try:
                result = subprocess.run(
                    list(argv), cwd=str(self._integration_path), capture_output=True, text=True,
                    timeout=self.config.check_timeout_s, check=False,
                )
            except subprocess.TimeoutExpired:
                outcomes.append(CheckOutcome(check_id, "timeout"))
                continue
            except OSError:
                outcomes.append(CheckOutcome(check_id, "infra"))
                continue
            outcomes.append(CheckOutcome(check_id, "pass" if result.returncode == 0 else "fail"))
        return outcomes

    def _merge(self, state: ZoneState, already_merged: list[str]) -> None:
        if not state.commit_sha or not state.branch:
            state.status = "rejected"
            state.reason = "merge_failed"
            self._emit_rejected(state)
            return
        try:
            state.pre_merge_sha = self._integration_head()
        except ZoneRunError:
            state.status = "rejected"
            state.reason = "merge_failed"
            self._emit_rejected(state)
            return
        self._emit("plan.zone.merge.started", {
            "run_id": self._run_id, "zone": state.zone.id, "branch": state.branch,
            "pre_merge_sha": state.pre_merge_sha,
        })
        try:
            diff = self._git_out("diff", "--name-only", f"{self._base}..{state.branch}")
        except ZoneRunError:
            state.status = "rejected"
            state.reason = "merge_failed"
            self._emit_rejected(state)
            return
        changed = tuple(line.strip() for line in diff.splitlines() if line.strip())
        if not changed:
            state.status = "rejected"
            state.reason = "no_changes"
            self._emit_rejected(state)
            return
        try:
            merge_plan = plan_merge(
                state.zone, worktree=str(self._integration_path),
                integration_branch=self._integration_branch, base_sha=self._base,
                zone_sha=state.commit_sha, pre_merge_sha=state.pre_merge_sha,
                changed_files=changed, already_merged=already_merged,
                zone_branch=state.branch,
            )
        except ZoneMergeError as exc:
            state.status = "rejected"
            state.reason = exc.code
            self._emit_rejected(state)
            return
        merged = self._git("merge", "--no-ff", "--no-edit", state.branch, cwd=self._integration_path)
        if merged.returncode != 0:
            self._git("merge", "--abort", cwd=self._integration_path)
            state.status = "rejected"
            state.reason = "merge_conflict"
            self._emit_rejected(state)
            return
        try:
            post = self._integration_head()
        except ZoneRunError:
            state.status = "rejected"
            state.reason = "merge_failed"
            self._emit_rejected(state)
            return
        checks = self._run_checks(state.zone)
        state.checks = [check.to_dict() for check in checks]
        outcome = evaluate_merge(merge_plan, post_merge_sha=post, checks=checks)
        if outcome.status == "merged":
            state.status = "merged"
            state.merge_sha = post
            state.reason = None
            already_merged.extend(changed)
            self._emit("plan.zone.merged", {
                "run_id": self._run_id, "zone": state.zone.id,
                "pre_merge_sha": state.pre_merge_sha, "merge_sha": post,
                "checks": state.checks,
            })
            if not self.keep_worktrees and state.child_id:
                self.manager.cleanup_zone(state.child_id)
            return
        state.status = "rejected"
        state.reason = outcome.reason or "check_failed"
        self._apply_rollback(outcome)
        self._emit_rejected(state)

    def _apply_rollback(self, outcome: Any) -> None:
        rollback = outcome.rollback
        if rollback is None:
            return
        for step in rollback.steps:
            try:
                subprocess.run(
                    list(step.argv), cwd=str(self.repo), capture_output=True, text=True,
                    timeout=_GIT_TIMEOUT_S, check=False,
                )
            except (OSError, subprocess.SubprocessError):
                continue

    def _emit_rejected(self, state: ZoneState) -> None:
        self._emit("plan.zone.rejected", {
            "run_id": self._run_id, "zone": state.zone.id, "reason": state.reason,
            "pre_merge_sha": state.pre_merge_sha,
        })
        self._emit_finished(state)

    def _cleanup(self, states: Mapping[str, ZoneState]) -> None:
        if self.keep_worktrees:
            return
        for state in states.values():
            if state.child_id:
                try:
                    self.manager.cleanup_zone(state.child_id)
                except Exception:  # noqa: BLE001 — уборка не меняет итог run
                    pass
        if self._integration_path.exists():
            try:
                self._git("worktree", "remove", "--force", str(self._integration_path))
            except (OSError, subprocess.SubprocessError):
                pass


def run_zone_plan(manager: ChildManager, *, repo: Path, plan: ZonePlan, zones_dir: Path,
                  base_sha: str | None = None, run_id: str | None = None,
                  config: object = None, checks: Mapping[str, str | Sequence[str]] | None = None,
                  observer: Observer | None = None, worktrees_root: Path | None = None,
                  keep_worktrees: bool | None = None,
                  guard_checks: Sequence[str] | None = None) -> ZoneRunResult:
    """Короткая точка входа: один вызов — один run."""
    return ZoneRunner(
        manager, repo=repo, plan=plan, zones_dir=zones_dir, base_sha=base_sha, run_id=run_id,
        config=config, checks=checks, observer=observer, worktrees_root=worktrees_root,
        keep_worktrees=keep_worktrees, guard_checks=guard_checks,
    ).run()
