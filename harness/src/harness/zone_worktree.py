"""F-01: argv-only plan for a zone worktree (core, no product imports).

S136-02: `children.py` и `zone_run.py` — ядро, поэтому общий план worktree
живёт здесь, а не в продуктовом `execution_base`. План только строится:
ни одна команда не исполняется.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .snapshot import run_safe_git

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


@dataclass(frozen=True)
class WorktreeCleanupResult:
    """Outcome of automatic unmodified worktree cleanup (H08-S01-08)."""

    worktree_path: str
    base_sha: str
    cleaned: bool
    reason: str
    head_sha: str | None = None
    has_commits: bool = False
    has_tracked_changes: bool = False
    has_untracked_files: bool = False
    branch_deleted: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "worktree_path": self.worktree_path,
            "base_sha": self.base_sha,
            "cleaned": self.cleaned,
            "reason": self.reason,
            "head_sha": self.head_sha,
            "has_commits": self.has_commits,
            "has_tracked_changes": self.has_tracked_changes,
            "has_untracked_files": self.has_untracked_files,
            "branch_deleted": self.branch_deleted,
        }


def maybe_cleanup(
    worktree_path: Path | str,
    base_sha: str,
    *,
    repo_root: Path | str | None = None,
    branch: str | None = None,
    delete_branch: bool = True,
    dry_run: bool = False,
    timeout: float = 30.0,
    runner: Callable[..., Any] = subprocess.run,
) -> WorktreeCleanupResult:
    """H08-S01-08: remove a zone worktree iff it is completely unmodified relative to `base_sha`.

    Compares HEAD commit against `base_sha`, tracked staged/unstaged diffs, and untracked files.
    Preserves the worktree (returning `cleaned=False` with reason) whenever any commit, tracked
    modification, untracked file, or git inspection error is detected.
    """
    if not isinstance(base_sha, str) or _SHA_RE.fullmatch(base_sha) is None:
        raise ZoneWorktreeError("base_sha")

    wt = Path(worktree_path)
    if not wt.exists() or not wt.is_dir():
        return WorktreeCleanupResult(
            worktree_path=str(wt),
            base_sha=base_sha,
            cleaned=False,
            reason="worktree_missing",
        )
    wt_resolved = wt.resolve(strict=True)

    base_res = run_safe_git(
        ["rev-parse", "--verify", f"{base_sha}^{{commit}}"],
        cwd=wt_resolved,
        timeout=timeout,
        runner=runner,
    )
    if base_res.returncode != 0:
        return WorktreeCleanupResult(
            worktree_path=str(wt_resolved),
            base_sha=base_sha,
            cleaned=False,
            reason="base_sha_unresolvable",
        )
    base_full_sha = base_res.stdout.strip()

    head_res = run_safe_git(
        ["rev-parse", "--verify", "HEAD"],
        cwd=wt_resolved,
        timeout=timeout,
        runner=runner,
    )
    if head_res.returncode != 0:
        return WorktreeCleanupResult(
            worktree_path=str(wt_resolved),
            base_sha=base_sha,
            cleaned=False,
            reason="git_head_error",
        )
    head_sha = head_res.stdout.strip()
    has_commits = head_sha != base_full_sha

    status_res = run_safe_git(
        ["status", "--porcelain=v1", "--untracked-files=all"],
        cwd=wt_resolved,
        timeout=timeout,
        runner=runner,
    )
    if status_res.returncode != 0:
        return WorktreeCleanupResult(
            worktree_path=str(wt_resolved),
            base_sha=base_sha,
            cleaned=False,
            reason="git_status_error",
            head_sha=head_sha,
            has_commits=has_commits,
        )

    has_tracked_changes = False
    has_untracked_files = False
    for line in status_res.stdout.splitlines():
        if not line:
            continue
        if line.startswith("?? "):
            has_untracked_files = True
        else:
            has_tracked_changes = True

    reasons: list[str] = []
    if has_commits:
        reasons.append("commits_ahead")
    if has_tracked_changes:
        reasons.append("tracked_changes")
    if has_untracked_files:
        reasons.append("untracked_files")

    if reasons:
        return WorktreeCleanupResult(
            worktree_path=str(wt_resolved),
            base_sha=base_sha,
            cleaned=False,
            reason=",".join(reasons),
            head_sha=head_sha,
            has_commits=has_commits,
            has_tracked_changes=has_tracked_changes,
            has_untracked_files=has_untracked_files,
        )

    if dry_run:
        return WorktreeCleanupResult(
            worktree_path=str(wt_resolved),
            base_sha=base_sha,
            cleaned=False,
            reason="unmodified_dry_run",
            head_sha=head_sha,
        )

    branch_to_delete = branch
    if branch_to_delete is None and delete_branch:
        sym_res = run_safe_git(
            ["symbolic-ref", "--quiet", "--short", "HEAD"],
            cwd=wt_resolved,
            timeout=timeout,
            runner=runner,
        )
        if sym_res.returncode == 0:
            candidate = sym_res.stdout.strip()
            if candidate:
                branch_to_delete = candidate

    if repo_root is not None:
        git_cwd = Path(repo_root).resolve(strict=True)
    else:
        common_res = run_safe_git(
            ["rev-parse", "--git-common-dir"],
            cwd=wt_resolved,
            timeout=timeout,
            runner=runner,
        )
        if common_res.returncode != 0 or not common_res.stdout.strip():
            return WorktreeCleanupResult(
                worktree_path=str(wt_resolved),
                base_sha=base_sha,
                cleaned=False,
                reason="git_common_dir_error",
                head_sha=head_sha,
            )
        common_dir = Path(common_res.stdout.strip())
        if not common_dir.is_absolute():
            common_dir = (wt_resolved / common_dir).resolve()
        git_cwd = common_dir.parent if common_dir.name == ".git" else common_dir

    remove_res = run_safe_git(
        ["worktree", "remove", str(wt_resolved)],
        cwd=git_cwd,
        timeout=timeout,
        runner=runner,
    )
    if remove_res.returncode != 0:
        return WorktreeCleanupResult(
            worktree_path=str(wt_resolved),
            base_sha=base_sha,
            cleaned=False,
            reason="worktree_remove_failed",
            head_sha=head_sha,
        )

    branch_deleted = False
    if delete_branch and branch_to_delete:
        del_res = run_safe_git(
            ["branch", "-d", branch_to_delete],
            cwd=git_cwd,
            timeout=timeout,
            runner=runner,
        )
        branch_deleted = del_res.returncode == 0

    return WorktreeCleanupResult(
        worktree_path=str(wt_resolved),
        base_sha=base_sha,
        cleaned=True,
        reason="unmodified_removed",
        head_sha=head_sha,
        branch_deleted=branch_deleted,
    )


maybeCleanup = maybe_cleanup


@dataclass(frozen=True)
class VariantTournamentPlan:
    """A/B sandbox plan: N isolated worktrees from the same ``base_sha``, never auto-merged."""

    run_id: str
    base_sha: str
    variants: tuple[ZoneWorktreePlan, ...]
    merge_allowed: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "base_sha": self.base_sha,
            "merge_allowed": self.merge_allowed,
            "variants": [variant.as_dict() for variant in self.variants],
        }


def plan_variant_tournament(
    base_sha: str,
    run_id: str,
    variant_ids: tuple[str, ...] | list[str],
    worktrees_root: Path,
) -> VariantTournamentPlan:
    """Plan an isolated A/B tournament of 2+ competing variants from one ``base_sha``.

    Each variant gets its own branch ``variants/<run_id>/<variant_id>`` and directory under
    ``worktrees_root`` so the user can switch and compare without merging drafts together.
    """
    if not isinstance(base_sha, str) or _SHA_RE.fullmatch(base_sha) is None:
        raise ZoneWorktreeError("base_sha")
    run = _safe_part(run_id, "run_id")
    if not isinstance(variant_ids, (list, tuple)) or len(variant_ids) < 2:
        raise ZoneWorktreeError("variant_ids_min_2")
    plans: list[ZoneWorktreePlan] = []
    seen: set[str] = set()
    for raw_id in variant_ids:
        vid = _safe_part(raw_id, "variant_id")
        if vid in seen:
            raise ZoneWorktreeError(f"duplicate_variant_id:{vid}")
        seen.add(vid)
        plans.append(
            plan_zone_worktree(
                base_sha,
                run,
                vid,
                worktrees_root,
                branch=f"variants/{run}/{vid}",
                directory=vid,
            )
        )
    return VariantTournamentPlan(
        run_id=run,
        base_sha=base_sha,
        variants=tuple(plans),
        merge_allowed=False,
    )
