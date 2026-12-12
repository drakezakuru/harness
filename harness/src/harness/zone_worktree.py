"""F-01: argv-only plan for a zone worktree (core, no product imports).

S136-02: `children.py` и `zone_run.py` — ядро, поэтому общий план worktree
живёт здесь, а не в продуктовом `execution_base`. План только строится:
ни одна команда не исполняется.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

_SAFE_PART_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")
_REF_FORBIDDEN = ("..", "@{", "//", "\\", " ", "\x00", "\n", "\t")


class ZoneWorktreeError(ValueError):
    """Некорректный план worktree зоны: ошибка планирования, а не повод угадывать."""


def _safe_part(value: str, code: str) -> str:
    if not isinstance(value, str) or _SAFE_PART_RE.fullmatch(value) is None:
        raise ZoneWorktreeError(code)
    return value


@dataclass(frozen=True)
class ZoneWorktreePlan:
    branch: str
    directory: str
    commands: tuple[tuple[str, ...], ...]

    def as_dict(self) -> dict[str, object]:
        return {"branch": self.branch, "directory": self.directory,
                "commands": [list(command) for command in self.commands]}


def plan_zone_worktree(
    base_sha: str,
    run_id: str,
    zone_id: str,
    worktrees_root: Path,
    *,
    branch: str | None = None,
    directory: str | None = None,
) -> ZoneWorktreePlan:
    """Plan one zone worktree ``zones/<run_id>/<zone_id>``; argv only, never executed.

    The directory is flat under ``worktrees_root`` (the run owns that root); the branch keeps
    the run and zone id. ``branch``/``directory`` are only for a pre-existing plan.
    """
    if not isinstance(base_sha, str) or _SHA_RE.fullmatch(base_sha) is None:
        raise ZoneWorktreeError("base_sha")
    run = _safe_part(run_id, "run_id")
    zone = _safe_part(zone_id, "zone_id")
    ref = branch if branch is not None else f"zones/{run}/{zone}"
    if not isinstance(ref, str) or any(part in ref for part in _REF_FORBIDDEN) or ref.endswith("/"):
        raise ZoneWorktreeError("branch")
    name = directory if directory is not None else zone
    if not isinstance(name, str) or name in {".", ".."} or "/" in name or "\\" in name:
        raise ZoneWorktreeError("directory")
    command = ("git", "worktree", "add", "-b", ref, str(Path(worktrees_root) / name), base_sha)
    return ZoneWorktreePlan(ref, name, (command,))
