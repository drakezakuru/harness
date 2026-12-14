"""F-01: argv-only plan for a zone worktree (core, no product imports).

S136-02: `children.py` и `zone_run.py` — ядро, поэтому общий план worktree
живёт здесь, а не в продуктовом `execution_base`. План только строится:
ни одна команда не исполняется.
"""

from __future__ import annotations

import os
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


@dataclass(frozen=True)
class SymlinkEscape:
    """A symlink inside a worktree whose resolved target escapes the worktree root."""

    link_path: str
    target: str
    resolved: str

    def as_dict(self) -> dict[str, str]:
        return {
            "link_path": self.link_path,
            "target": self.target,
            "resolved": self.resolved,
        }


def check_worktree_symlinks(
    worktree_root: Path | str,
    *,
    ignore_git_dir: bool = True,
) -> tuple[SymlinkEscape, ...]:
    """H08-S10-12: verify no symlink inside `worktree_root` escapes the worktree root."""
    try:
        root = Path(worktree_root).resolve(strict=True)
    except OSError as exc:
        raise ZoneWorktreeError("worktree_root_invalid") from exc
    if not root.is_dir():
        raise ZoneWorktreeError("worktree_root_invalid")

    escapes: list[SymlinkEscape] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        if ignore_git_dir and ".git" in dirnames:
            dirnames.remove(".git")

        # Inspect directory entries (including directory symlinks) and file entries.
        for name in sorted(dirnames) + sorted(filenames):
            if ignore_git_dir and name == ".git":
                continue
            entry = current / name
            if not entry.is_symlink():
                continue
            try:
                raw_target = os.readlink(entry)
                resolved = entry.resolve(strict=False)
            except OSError:
                escapes.append(
                    SymlinkEscape(
                        link_path=entry.relative_to(root).as_posix(),
                        target="<unreadable>",
                        resolved="<unreadable>",
                    )
                )
                continue
            if not resolved.is_relative_to(root):
                escapes.append(
                    SymlinkEscape(
                        link_path=entry.relative_to(root).as_posix(),
                        target=raw_target,
                        resolved=str(resolved),
                    )
                )
    return tuple(escapes)


def verify_worktree_symlinks(
    worktree_root: Path | str,
    *,
    ignore_git_dir: bool = True,
) -> None:
    """Fail-closed worktree symlink self-check: raises ZoneWorktreeError on any escape."""
    escapes = check_worktree_symlinks(worktree_root, ignore_git_dir=ignore_git_dir)
    if escapes:
        sample = ", ".join(escape.link_path for escape in escapes[:5])
        raise ZoneWorktreeError(f"worktree_symlink_escape: {sample}")
