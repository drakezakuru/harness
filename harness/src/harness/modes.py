"""Session phases (plan/build) and the plan artifact gate (`S133-01`, `S135-06`, `S137-19`, `S139-18`).

The phase is a property of the session, not of the global config: the loop keeps
it in checkpoint state, `restore()` re-applies it, and every caller can override
it explicitly (`--mode plan|build`).  In the hard read-only Plan phase the action
table is narrowed here — not only in the prompt — and the plan file is the only
thing the agent may write.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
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
