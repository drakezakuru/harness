"""Session phases (plan/build) and the plan artifact gate (`S133-01`, `S135-06`, `S137-19`, `S139-18`).

The phase is a property of the session, not of the global config: the loop keeps
it in checkpoint state, `restore()` re-applies it, and every caller can override
it explicitly (`--mode plan|build`).  In the hard read-only Plan phase the action
table is narrowed here — not only in the prompt — and the plan file is the only
thing the agent may write.
"""

from __future__ import annotations

import json
import re
import subprocess
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .atomic_write import atomic_write_text
from .safety import redact

PHASE_PLAN = "plan"
PHASE_BUILD = "build"
PHASES = frozenset({PHASE_PLAN, PHASE_BUILD})

# `--mode` values that select a phase instead of an approval mode. `architect`
# is the aider-style name for "plan with the architect route"; `act` is `build`.
MODE_PHASE_ALIASES: dict[str, str] = {
    "plan": PHASE_PLAN,
    "architect": PHASE_PLAN,
    "build": PHASE_BUILD,
    "act": PHASE_BUILD,
}

# Hard read-only Plan phase (S135-06): read/search/web/ask/finish and the
# plan-state helpers. Mutating actions (`write`, `str_replace`, `edit`,
# `browser_*`, `mcp_call`) are absent by design; `spawn` is additionally
# restricted to read-only roles inside the loop.
PLAN_ALLOWED_ACTIONS = frozenset({
    "read", "grep", "search_text", "search_files", "skill_view", "code_map",
    "web_search", "web_fetch", "ask_user", "finish", "plan_write",
    "todo_write", "todo_read", "stage_start", "stage_finish", "jev_ask",
    "spawn", "wait_children",
})

# S137-19: the plan file is the only write allowed in the Plan phase.
PLAN_WRITE_ACTION = "plan_write"
PLAN_DIRNAME = "plan"
MAX_PLAN_CHARS = 200_000
MAX_PLAN_FILES = 30
MAX_PLAN_RISKS = 12
MAX_PLAN_CHECKS = 20
MAX_PLAN_SUMMARY = 500

PLAN_MODE_PROMPT = (
    "РЕЖИМ PLAN (жёсткая read-only фаза): тебе доступны только чтение, поиск, web, ask_user, "
    "todo/stage и plan_write. Изменять файлы проекта, браузер и MCP запрещены — это отказ уровня "
    "исполнения, а не совет. Не реализуй задачу: изучи её и составь план. "
    "Когда план готов, вызови действие plan_write с params.plan (markdown), summary, files_planned, "
    "risks, checks: оно запишет единственный разрешённый файл плана и передаст его владельцу на ревью "
    "(пауза waiting_plan). После одобрения владелец переключит сессию в build (/build) и применит план. "
    "Если владелец просит перейти к реализации — не делай этого сам, попроси переключиться в build."
)

PLAN_REFUSAL_TEXT = (
    "Действие {action} запрещено в режиме plan: разрешены только чтение/поиск/web/ask_user/finish, "
    "а единственная запись — plan_write. План не реализуется: заверши plan_write и дождись ревью владельца; "
    "переход к реализации — только явной командой /build (или --mode build)."
)

PLAN_WRITTEN_TEXT = (
    "План записан: {path} (plan_id {plan_id}). Продолжать правки в режиме plan нельзя; "
    "передай план владельцу через ревью."
)

PLAN_REVIEW_PROMPT = "План {plan_id} записан в {path}. Одобрить (approve), доработать (revise) или остановить (stop)?"


class PlanModeError(ValueError):
    """Invalid plan artifact request (empty plan, oversized fields, path escape)."""


def phase_from_mode(value: str | None) -> str | None:
    """Map a CLI/REPL `--mode` value to a phase; approval-mode names return None."""
    if not isinstance(value, str):
        return None
    return MODE_PHASE_ALIASES.get(value.strip().lower())


def split_cli_mode(value: str | None, *, approval_modes: frozenset[str]) -> tuple[str | None, str | None]:
    """Split `--mode` into `(phase, approval_mode)`.

    `plan`/`architect` select the Plan phase and keep the default approval mode;
    `build`/`act` select the Build phase; approval-name values only set approval.
    """
    if value is None:
        return None, None
    lowered = value.strip().lower()
    phase = MODE_PHASE_ALIASES.get(lowered)
    if phase is not None:
        return phase, None
    if lowered in approval_modes:
        return None, lowered
    raise ValueError(f"неизвестный режим: {value!r}")


MODE_DEPRECATION_WARNING = (
    "предупреждение: --mode устарел; используйте --approval {careful,smart,ultra,always} "
    "для подтверждений и --phase {plan,build} для фазы"
)


class ModeFlagConflict(ValueError):
    """`--mode` given together with `--approval`/`--phase` (usage error)."""


def resolve_cli_flags(
    *, mode: str | None, approval: str | None, phase: str | None, approval_modes: frozenset[str],
) -> tuple[str | None, str | None]:
    """W045-04: `(phase, approval)` from `--approval`/`--phase` or the legacy `--mode` alias.

    `--mode` keeps its old meaning through `split_cli_mode`; mixing it with the
    new flags is ambiguous and raises `ModeFlagConflict`. `--phase` accepts the
    aliases `architect` (= plan) and `act` (= build).
    """
    if mode is not None and (approval is not None or phase is not None):
        both = " и ".join(flag for flag, value in (("--approval", approval), ("--phase", phase)) if value is not None)
        raise ModeFlagConflict(f"--mode несовместим с {both}: укажите только --approval/--phase")
    if mode is not None:
        return split_cli_mode(mode, approval_modes=approval_modes)
    resolved_phase = None
    if phase is not None:
        resolved_phase = MODE_PHASE_ALIASES.get(phase.strip().lower())
        if resolved_phase is None:
            raise ValueError(f"неизвестная фаза: {phase!r}")
    resolved_approval = None
    if approval is not None:
        resolved_approval = approval.strip().lower()
        if resolved_approval not in approval_modes:
            raise ValueError(f"неизвестный режим подтверждений: {approval!r}")
    return resolved_phase, resolved_approval


def plan_allowed(full: frozenset[str], *, root: bool) -> frozenset[str]:
    """Narrow a role's action set to the hard read-only Plan phase."""
    narrowed = frozenset(full) & PLAN_ALLOWED_ACTIONS
    if not root:
        narrowed = narrowed - {PLAN_WRITE_ACTION, "spawn", "wait_children"}
    return narrowed


def _clean_text(value: Any, limit: int) -> str:
    return redact(str(value or "")).strip()[:limit]


def _clean_list(value: Any, *, limit: int, item_limit: int) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise PlanModeError("files_planned/risks/checks должны быть списками строк")
    out: list[str] = []
    for item in value[:limit]:
        if not isinstance(item, str):
            raise PlanModeError("files_planned/risks/checks должны быть списками строк")
        clean = _clean_text(item, item_limit)
        if clean:
            out.append(clean)
    return list(dict.fromkeys(out))


_REL_PATH_RE = re.compile(r"[\w./ -]+")


def _clean_files(value: Any) -> list[str]:
    files = _clean_list(value, limit=MAX_PLAN_FILES, item_limit=240)
    safe: list[str] = []
    for path in files:
        if path.startswith("/") or ".." in Path(path).parts or not _REL_PATH_RE.fullmatch(path):
            continue
        safe.append(path)
    return safe


@dataclass(frozen=True)
class PlanArtifact:
    """One written plan file handed to the owner for review."""

    plan_id: str
    seq: int
    path: str  # absolute path on disk
    summary: str
    content: str
    files_planned: tuple[str, ...] = ()
    risks: tuple[str, ...] = ()
    checks: tuple[str, ...] = ()

    @property
    def rel_path(self) -> str:
        return f"{PLAN_DIRNAME}/{Path(self.path).name}"

    def protocol_payload(self) -> dict[str, Any]:
        """Fields accepted by the `plan.ready` cycle event."""
        return {
            "plan_id": self.plan_id,
            "summary": self.summary,
            "files_planned": list(self.files_planned),
            "risks": list(self.risks),
        }

    def review_payload(self) -> dict[str, Any]:
        """The same payload plus the file and content for the build run."""
        return {
            **self.protocol_payload(),
            "plan_path": self.path,
            "plan_content": self.content,
            "checks": list(self.checks),
        }

    def checkpoint_payload(self) -> dict[str, Any]:
        return {
            **self.protocol_payload(),
            "plan_path": self.path,
            "plan_content": self.content[:MAX_PLAN_CHARS],
            "checks": list(self.checks),
            "seq": self.seq,
        }


def _plan_markdown(artifact: PlanArtifact) -> str:
    lines = [f"# План {artifact.plan_id}", ""]
    if artifact.summary:
        lines += [artifact.summary, ""]
    if artifact.files_planned:
        lines += ["## Файлы", *[f"- {path}" for path in artifact.files_planned], ""]
    if artifact.risks:
        lines += ["## Риски", *[f"- {risk}" for risk in artifact.risks], ""]
    if artifact.checks:
        lines += ["## Проверки", *[f"- {check}" for check in artifact.checks], ""]
    lines += ["## План", artifact.content, ""]
    return "\n".join(lines)


def _next_seq(plan_dir: Path) -> int:
    try:
        names = [p.stem for p in plan_dir.glob("plan-*.md") if p.is_file()]
    except OSError:
        return 1
    seqs = [int(name.split("-", 1)[1]) for name in names if name.split("-", 1)[1].isdigit()]
    return (max(seqs) + 1) if seqs else 1


def write_plan_artifact(session_dir: str | Path, params: dict[str, Any]) -> PlanArtifact:
    """Write the single allowed Plan-phase file and return its public artifact.

    The path is generated by the harness (`<session>/plan/plan-N.md`); the model
    never supplies it. All human-readable fields go through `redact`.
    """
    plan = params.get("plan", params.get("content"))
    if not isinstance(plan, str) or not plan.strip():
        raise PlanModeError("plan_write требует непустой params.plan (markdown)")
    content = redact(plan.strip())[:MAX_PLAN_CHARS]
    summary = _clean_text(params.get("summary"), MAX_PLAN_SUMMARY)
    files = _clean_files(params.get("files_planned") or params.get("files"))
    risks = _clean_list(params.get("risks"), limit=MAX_PLAN_RISKS, item_limit=250)
    checks = _clean_list(params.get("checks"), limit=MAX_PLAN_CHECKS, item_limit=300)
    root = Path(session_dir).expanduser().resolve()
    plan_dir = (root / PLAN_DIRNAME).resolve()
    if plan_dir != root and root not in plan_dir.parents:
        raise PlanModeError("каталог плана вне сессии")
    plan_dir.mkdir(parents=True, exist_ok=True)
    seq = _next_seq(plan_dir)
    artifact = PlanArtifact(
        plan_id=f"pl-{uuid.uuid4().hex[:12]}", seq=seq, path=str(plan_dir / f"plan-{seq}.md"),
        summary=summary, content=content, files_planned=tuple(files), risks=tuple(risks), checks=tuple(checks),
    )
    target = Path(artifact.path).resolve()
    if target.parent != plan_dir:
        raise PlanModeError("план должен лежать в каталоге сессии")
    atomic_write_text(target, _plan_markdown(artifact), mode=0o600, create_parents=True)
    return artifact


def artifact_from_checkpoint(raw: Any) -> PlanArtifact | None:
    """Rebuild a pending plan artifact from checkpoint data (defensive)."""
    if not isinstance(raw, dict):
        return None
    plan_id = raw.get("plan_id")
    path = raw.get("plan_path")
    if not isinstance(plan_id, str) or not plan_id or not isinstance(path, str) or not path:
        return None
    content = raw.get("plan_content")
    summary = raw.get("summary")
    files = raw.get("files_planned")
    risks = raw.get("risks")
    checks = raw.get("checks")
    return PlanArtifact(
        plan_id=plan_id,
        seq=int(raw.get("seq") or 0),
        path=path,
        summary=summary if isinstance(summary, str) else "",
        content=content if isinstance(content, str) else "",
        files_planned=tuple(x for x in files if isinstance(x, str)) if isinstance(files, list) else (),
        risks=tuple(x for x in risks if isinstance(x, str)) if isinstance(risks, list) else (),
        checks=tuple(x for x in checks if isinstance(x, str)) if isinstance(checks, list) else (),
    )


# --- H08-S02-07: plan -> build structured handover block ---
HANDOVER_HEADING = "## Plan-to-Build Handover"
HANDOVER_SECTIONS = ("Discoveries", "Relevant Files", "Implementation Notes")


def _clean_handover_items(items: Sequence[str]) -> tuple[str, ...]:
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        clean = " ".join(redact(item).split())
        if clean:
            out.append(clean)
    return tuple(dict.fromkeys(out))


def _clean_handover_files(items: Sequence[str]) -> tuple[str, ...]:
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        clean = redact(item).strip()
        if not clean or clean.startswith("/") or ".." in Path(clean).parts or not _REL_PATH_RE.fullmatch(clean):
            continue
        out.append(clean)
    return tuple(dict.fromkeys(out))


@dataclass(frozen=True)
class PlanHandover:
    """Structured handover passed from Plan phase to Build phase without duplicating `plan-N.md`."""

    plan_id: str = ""
    plan_path: str = ""
    discoveries: tuple[str, ...] = ()
    relevant_files: tuple[str, ...] = ()
    implementation_notes: tuple[str, ...] = ()
    from_phase: str = PHASE_PLAN
    to_phase: str = PHASE_BUILD

    def to_dict(self) -> dict[str, Any]:
        return {
            "from_phase": self.from_phase,
            "to_phase": self.to_phase,
            "plan_id": self.plan_id,
            "plan_path": self.plan_path,
            "discoveries": list(self.discoveries),
            "relevant_files": list(self.relevant_files),
            "implementation_notes": list(self.implementation_notes),
        }

    def format_block(self) -> str:
        return format_handover_block(self)


def build_plan_to_build_handover(
    artifact: PlanArtifact | Mapping[str, Any] | None = None,
    *,
    discoveries: Sequence[str] = (),
    relevant_files: Sequence[str] = (),
    implementation_notes: Sequence[str] = (),
    from_phase: str = PHASE_PLAN,
    to_phase: str = PHASE_BUILD,
) -> PlanHandover:
    """Build a structured Plan -> Build handover without duplicating raw `plan-N.md` text."""
    src_phase = phase_from_mode(from_phase) or str(from_phase or "").strip().lower()
    dst_phase = phase_from_mode(to_phase) or str(to_phase or "").strip().lower()
    if src_phase != PHASE_PLAN or dst_phase != PHASE_BUILD:
        raise PlanModeError(
            f"handover поддерживается только при переходе plan -> build, получено {from_phase!r} -> {to_phase!r}"
        )

    plan_id = ""
    plan_path = ""
    summary = ""
    artifact_files: list[str] = []
    artifact_notes: list[str] = []

    if isinstance(artifact, PlanArtifact):
        plan_id = redact(artifact.plan_id).strip()
        plan_path = redact(artifact.rel_path if artifact.path else "").strip()
        summary = " ".join(redact(artifact.summary).split())
        artifact_files.extend(artifact.files_planned)
        artifact_notes.extend(f"Risk: {r}" for r in artifact.risks if isinstance(r, str) and r.strip())
        artifact_notes.extend(f"Check: {c}" for c in artifact.checks if isinstance(c, str) and c.strip())
    elif isinstance(artifact, Mapping):
        raw_id = artifact.get("plan_id")
        if isinstance(raw_id, str):
            plan_id = redact(raw_id).strip()
        raw_path = artifact.get("plan_path")
        if isinstance(raw_path, str) and raw_path.strip():
            plan_path = redact(f"{PLAN_DIRNAME}/{Path(raw_path).name}").strip()
        raw_summary = artifact.get("summary")
        if isinstance(raw_summary, str):
            summary = " ".join(redact(raw_summary).split())
        raw_files = artifact.get("files_planned")
        if isinstance(raw_files, Sequence) and not isinstance(raw_files, (str, bytes)):
            artifact_files.extend(x for x in raw_files if isinstance(x, str))
        raw_risks = artifact.get("risks")
        if isinstance(raw_risks, Sequence) and not isinstance(raw_risks, (str, bytes)):
            artifact_notes.extend(f"Risk: {r}" for r in raw_risks if isinstance(r, str) and r.strip())
        raw_checks = artifact.get("checks")
        if isinstance(raw_checks, Sequence) and not isinstance(raw_checks, (str, bytes)):
            artifact_notes.extend(f"Check: {c}" for c in raw_checks if isinstance(c, str) and c.strip())
    elif artifact is not None:
        raise PlanModeError("artifact должен быть PlanArtifact, mapping или None")

    discovery_items = list(discoveries)
    if not discovery_items and summary:
        discovery_items.append(summary)

    merged_files = [*artifact_files, *relevant_files]
    merged_notes = [*implementation_notes, *artifact_notes]

    return PlanHandover(
        plan_id=plan_id,
        plan_path=plan_path,
        discoveries=_clean_handover_items(discovery_items),
        relevant_files=_clean_handover_files(merged_files),
        implementation_notes=_clean_handover_items(merged_notes),
        from_phase=PHASE_PLAN,
        to_phase=PHASE_BUILD,
    )


def format_handover_block(handover: PlanHandover) -> str:
    """Render a `PlanHandover` into a 3-section Markdown block for the Build phase."""
    lines: list[str] = [HANDOVER_HEADING]
    if handover.plan_id or handover.plan_path:
        ref = " ".join(
            part for part in (
                handover.plan_id,
                f"({handover.plan_path})" if handover.plan_path else "",
            ) if part
        )
        lines.append(f"Plan reference: {ref}")
    lines.append("")

    def _append_section(title: str, items: tuple[str, ...]) -> None:
        lines.append(f"### {title}")
        if items:
            lines.extend(f"- {item}" for item in items)
        else:
            lines.append("- (none)")
        lines.append("")

    _append_section("Discoveries", handover.discoveries)
    _append_section("Relevant Files", handover.relevant_files)
    _append_section("Implementation Notes", handover.implementation_notes)
    return "\n".join(lines).rstrip() + "\n"


# --- S133-10: критерии приёмки ---
_CONTAINS_PREFIX = "contains:"


def acceptance_contains_marker(text: str) -> str | None:
    """Marker of a ``contains:<маркер>`` criterion; None for every other criterion kind.

    A ``contains:`` criterion is closed only by a successful check whose output contains
    the marker — a passed check without that line is not proof.
    """
    raw = str(text or "").strip()
    if not raw.lower().startswith(_CONTAINS_PREFIX):
        return None
    return raw[len(_CONTAINS_PREFIX):].strip()


def check_output_closes(text: str, *, passed: bool, output: str = "") -> bool:
    """Whether one check outcome closes a criterion: success and, for contains:, the marker."""
    if not passed:
        return False
    marker = acceptance_contains_marker(text)
    if marker is None:
        return True
    return bool(marker) and marker in str(output or "")


def build_acceptance_board(plan_text: str, *, emit: Callable[[str, Mapping[str, Any]], None] | None = None):
    """Criteria of a WORK-like plan (``acceptance:`` fields) as an ``AcceptanceBoard``.

    Uses the same IDs as the zone briefs (``<item>/<index>``) so a zone report and the
    root cycle speak about the same criteria. No items → None (task without criteria).
    """
    from .acceptance import AcceptanceBoard, Criterion
    from .zone_plan import ZonePlanError, acceptance_kind, parse_plan_items

    try:
        items = parse_plan_items(plan_text or "")
    except ZonePlanError:
        # plan_write is free markdown: a text without WORK items simply has no criteria.
        return None
    criteria: list[Criterion] = []
    for item in items:
        for index, text in enumerate(item.acceptance, start=1):
            kind = acceptance_kind(text)
            criteria.append(Criterion(
                id=f"{item.id}/{index}", text=text, kind=kind, required=True,
                evidence=(),
            ))
    if not criteria:
        return None
    return AcceptanceBoard(criteria, emit=emit)


# --- F-01: plan_split / plan_run ---
ZONES_DIRNAME = "zones"
PLAN_SPLIT_PLAN = "PLAN.md"
ZONE_MAP_NAME = "ZONE-MAP.toml"
_RUN_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")


class ZoneIntegrationError(ValueError):
    """plan_split/plan_run refused before touching zones (no plan, no git, bad run id)."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)

    def __str__(self) -> str:
        return f"{self.code}: {super().__str__()}"


def new_run_id() -> str:
    return f"zr-{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{uuid.uuid4().hex[:4]}"


def validate_run_id(value: str | None) -> str:
    if value is None:
        return new_run_id()
    if not isinstance(value, str) or _RUN_ID_RE.fullmatch(value) is None:
        raise ZoneIntegrationError("invalid_run_id", "run_id должен быть слагом [a-z0-9-], до 64 символов")
    return value


def session_zones_dir(session_dir: str | Path) -> Path:
    return Path(session_dir) / ZONES_DIRNAME


def _git_head(workspace: Path) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(workspace), "rev-parse", "--verify", "HEAD^{commit}"],
            capture_output=True, text=True, timeout=120.0, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ZoneIntegrationError("not_a_git_repo", f"git недоступен: {type(exc).__name__}") from None
    if result.returncode != 0 or not result.stdout.strip():
        raise ZoneIntegrationError("not_a_git_repo", "workspace не git-репозиторий или HEAD не разрешается")
    return result.stdout.strip()


def _zone_map(zone_map_text: str | None, workspace: Path):
    from .zone_plan import load_zone_map, parse_zone_map

    if zone_map_text is not None:
        return parse_zone_map(zone_map_text)
    candidate = Path(workspace) / "zone-map.toml"
    if candidate.is_file():
        return load_zone_map(candidate)
    return None


def split_plan_zones(
    plan_text: str,
    *,
    session_dir: str | Path,
    workspace: str | Path,
    config: Any,
    allowlist: Mapping[str, Any] | Sequence[str],
    zone_map_text: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Parse a WORK-like plan, write ``<session>/zones/<run_id>/`` briefs and ``zones.json``.

    The only write root is ``<session>/zones/``; the workspace is read for git HEAD and
    the optional zone map. A plan without items or with a missing check fails closed.
    """
    from .zone_plan import BriefContext, brief_sha256, build_zone_plan, parse_plan_items, render_brief

    text = str(plan_text or "").strip()
    if not text:
        raise ZoneIntegrationError("empty_plan", "plan_split: план пуст")
    items = parse_plan_items(text)
    if not items:
        raise ZoneIntegrationError("empty_plan", "plan_split: в плане нет пунктов S1xx-xx")
    parallel = int(getattr(config, "parallel", 3))
    max_zones = int(getattr(config, "max_zones", 12))
    plan = build_zone_plan(items, _zone_map(zone_map_text, Path(workspace)), parallel=parallel,
                           max_zones=max_zones, allowlist=allowlist)
    rid = validate_run_id(run_id)
    base_sha = _git_head(Path(workspace))
    run_dir = session_zones_dir(session_dir) / rid
    run_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(run_dir / PLAN_SPLIT_PLAN, redact(text) + "\n", mode=0o600, create_parents=True)
    if zone_map_text:
        atomic_write_text(run_dir / ZONE_MAP_NAME, redact(zone_map_text), mode=0o600, create_parents=True)
    worktrees_root = run_dir / "worktrees"
    briefs: dict[str, str] = {}
    zones: list[dict[str, Any]] = []
    for zone in plan.zones:
        context = BriefContext(
            base_sha=base_sha, branch=f"zones/{rid}/{zone.id}",
            worktree=str(worktrees_root / zone.id), run_id=rid, checks=allowlist,
            integration_branch=f"zones/{rid}/integration",
        )
        brief = render_brief(zone, plan, context)
        digest = brief_sha256(brief)
        atomic_write_text(run_dir / zone.id / "BRIEF.md", brief, mode=0o600, create_parents=True)
        briefs[zone.id] = digest
        zones.append({
            **zone.to_dict(), "brief_sha256": digest,
            "brief": f"{zone.id}/BRIEF.md", "status": "planned",
            "branch": context.branch, "worktree": context.worktree,
        })
    report: dict[str, Any] = {
        "schema": 1,
        "run_id": rid,
        "plan_sha256": plan.plan_sha256,
        "base_sha": base_sha,
        "integration_branch": f"zones/{rid}/integration",
        "status": "planned",
        "config": {
            "parallel": plan.parallel,
            "max_zones": max_zones,
            "zone_steps": getattr(config, "zone_steps", 60),
            "zone_seconds": getattr(config, "zone_seconds", 1800.0),
        },
        "plan_file": PLAN_SPLIT_PLAN,
        "zone_map": ZONE_MAP_NAME if zone_map_text else None,
        "waves": [wave.to_dict() for wave in plan.waves],
        "zones": zones,
        "briefs": briefs,
        "matcher": plan.matcher,
    }
    atomic_write_text(run_dir / "zones.json", redact(json.dumps(report, ensure_ascii=False, indent=2)) + "\n",
                      mode=0o600, create_parents=True)
    return report


def latest_split_run(session_dir: str | Path) -> str | None:
    """Newest ``<session>/zones/<run_id>`` that has a plan file, or None."""
    root = session_zones_dir(session_dir)
    try:
        names = sorted(
            (entry.name for entry in root.iterdir()
             if entry.is_dir() and _RUN_ID_RE.fullmatch(entry.name) and (entry / PLAN_SPLIT_PLAN).is_file()),
            reverse=True,
        )
    except OSError:
        return None
    return names[0] if names else None


def load_split_run(session_dir: str | Path, run_id: str | None = None) -> tuple[Path, str, str | None]:
    """`(run_dir, plan_text, zone_map_text)` of a split run; refuses a missing run."""
    rid = latest_split_run(session_dir) if run_id is None else validate_run_id(run_id)
    if rid is None:
        raise ZoneIntegrationError("run_not_found", "в сессии нет размеченного плана: сначала plan split")
    run_dir = session_zones_dir(session_dir) / rid
    try:
        plan_text = (run_dir / PLAN_SPLIT_PLAN).read_text(encoding="utf-8")
    except OSError:
        raise ZoneIntegrationError("run_not_found", f"нет {PLAN_SPLIT_PLAN} для run {rid}") from None
    zone_map_text = None
    candidate = run_dir / ZONE_MAP_NAME
    if candidate.is_file():
        try:
            zone_map_text = candidate.read_text(encoding="utf-8")
        except OSError:
            zone_map_text = None
    return run_dir, plan_text, zone_map_text


def run_split_zones(
    manager: Any,
    *,
    session_dir: str | Path,
    workspace: str | Path,
    config: Any,
    allowlist: Mapping[str, Any] | Sequence[str],
    run_id: str | None = None,
    observer: Callable[[str, dict[str, Any]], None] | None = None,
):
    """Run waves 2–3 and the sequential merge for a plan written by ``plan_split``."""
    from .zone_plan import build_zone_plan, parse_plan_items
    from .zone_run import run_zone_plan

    run_dir, plan_text, zone_map_text = load_split_run(session_dir, run_id)
    items = parse_plan_items(plan_text)
    if not items:
        raise ZoneIntegrationError("empty_plan", "в сохранённом плане нет пунктов S1xx-xx")
    plan = build_zone_plan(items, _zone_map(zone_map_text, Path(workspace)),
                           parallel=int(getattr(config, "parallel", 3)),
                           max_zones=int(getattr(config, "max_zones", 12)), allowlist=allowlist)
    return run_zone_plan(
        manager, repo=Path(workspace), plan=plan, zones_dir=run_dir, run_id=run_dir.name,
        config=config, checks=allowlist, observer=observer,
    )
