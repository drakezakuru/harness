"""S135-04: optional auto-commit after a successful batch of edits.

Default is OFF. When enabled, the committer stages and commits only the files the agent
actually wrote in this session (`per_step` at the next non-mutating step, `per_task` at
finish). The message is deterministic (action + workspace paths, optional trailer
`Co-authored-by: sqwidix (<model>)`), there is no model call, no push, no `--no-verify`,
and a file that was already dirty before the agent touched it is reported and excluded.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .safety import redact

GIT_TIMEOUT_S = 20.0
MAX_MESSAGE_CHARS = 1000
AUTO_COMMIT_MODES = frozenset({"off", "per_step", "per_task"})


class AutoCommitError(RuntimeError):
    """A git command failed; the caller journals it and continues."""


class AutoCommitter:
    def __init__(
        self,
        workspace: Path,
        *,
        mode: str,
        message: str = "auto",
        trailer: bool = True,
        model: str = "",
        journal: Callable[[dict[str, Any]], None] | None = None,
        out: Callable[[str], None] | None = None,
        guard: Callable[[list[str]], None] | None = None,
        shell_hints: Callable[..., str] | None = None,
    ) -> None:
        if mode not in AUTO_COMMIT_MODES - {"off"}:
            raise ValueError(f"auto_commit: неизвестный режим {mode!r}")
        self._workspace = Path(workspace)
        self._mode, self._template, self._trailer = mode, message, bool(trailer)
        self._model = " ".join(str(model).split())[:80]
        self._journal, self._out = journal, out
        self._guard = guard
        self._shell_hints = shell_hints
        self._pending: dict[str, str] = {}
        self._ours: set[str] = set()
        self._dirty: set[str] = set()
        self._repo: Path | None | bool = None

    # --- git plumbing ---
    def _git(self, args: list[str]) -> str:
        if self._guard is not None:
            try:
                self._guard(args)
            except (OSError, ValueError, RuntimeError) as exc:
                raise AutoCommitError(redact(str(exc))) from None
        try:
            proc = subprocess.run(
                ["git", *args],
                cwd=self._workspace,
                capture_output=True,
                text=True,
                timeout=GIT_TIMEOUT_S,
                check=False,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise AutoCommitError(f"git {args[0]} не запустился: {exc.__class__.__name__}") from None
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            tail = detail[-1][:300] if detail else f"код {proc.returncode}"
            if self._shell_hints is not None:
                tail = self._shell_hints(shlex.join(("git", *args)), tail, stderr=proc.stderr,
                                         exit_code=proc.returncode)
            raise AutoCommitError(f"git {args[0]}: {redact(tail)}")
        return proc.stdout

    def _repo_root(self) -> Path | None:
        if self._repo is False:
            return None
        if self._repo is None:
            try:
                top = self._git(["rev-parse", "--show-toplevel"]).strip()
            except AutoCommitError:
                self._repo = False
                return None
            if not top:
                self._repo = False
                return None
            self._repo = Path(top).resolve()
        return self._repo  # type: ignore[return-value]

    def _repo_rel(self, rel: str) -> str | None:
        """Workspace-relative path as passed to git: every command runs with cwd=workspace."""
        return rel if self._repo_root() is not None else None

    def _is_dirty(self, repo_rel: str) -> bool:
        try:
            return bool(self._git(["status", "--porcelain", "--untracked-files=all", "--", repo_rel]).strip())
        except AutoCommitError:
            # An unreadable status is not proof of cleanliness: treat it as dirty (exclude).
            return True

    def _is_ignored(self, repo_rel: str) -> bool:
        try:
            proc = subprocess.run(
                ["git", "check-ignore", "-q", "--", repo_rel],
                cwd=self._workspace, capture_output=True, text=True, timeout=GIT_TIMEOUT_S, check=False,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            )
        except (OSError, subprocess.SubprocessError):
            return False
        # 0 — ignored (untracked, matched by .gitignore/global excludes), 1 — not ignored.
        return proc.returncode == 0

    # --- cycle hooks ---
    def before_write(self, rel: str) -> None:
        """Remember whether the target had uncommitted changes before this write."""
        try:
            if rel in self._ours or rel in self._dirty:
                return
            repo_rel = self._repo_rel(rel)
            if repo_rel is None:
                return
            if self._is_dirty(repo_rel):
                self._dirty.add(rel)
        except Exception:  # noqa: BLE001 — a git probe never blocks the actual write
            self._dirty.add(rel)  # unknown status: exclude the path from auto-commit

    def note_written(self, action: str, rel: str) -> None:
        try:
            self._ours.add(rel)
            if rel in self._dirty:
                self._emit({"ok": False, "skipped": "dirty_before_write", "path": rel})
                self._say(f"авто-коммит: {rel} был изменён до записи агента — в коммит не попадёт")
                return
            self._pending.setdefault(rel, action)
        except Exception:  # noqa: BLE001 — journaling an exclusion must not break the step
            return

    def flush(self, kind: str) -> str | None:
        """Commit pending paths; any failure is journaled, never raised into the cycle."""
        try:
            return self._flush(kind)
        except Exception as exc:  # noqa: BLE001 — auto-commit must never break a finish/step
            self._emit({"ok": False, "error": f"{exc.__class__.__name__}: {str(exc)[:300]}"})
            return None

    def _flush(self, kind: str) -> str | None:
        """Commit pending paths; `kind` is `step` (per_step only) or `task` (both modes)."""
        if kind != "task" and self._mode != "per_step":
            return None
        if not self._pending:
            return None
        pending, self._pending = self._pending, {}
        repo = self._repo_root()
        if repo is None:
            self._emit({"ok": False, "skipped": "not_a_git_repo", "paths": sorted(pending)})
            return None
        ignored = sorted(rel for rel in pending if self._is_ignored(rel))
        if ignored:
            self._emit({"ok": False, "skipped": "gitignored", "paths": ignored})
            self._say(f"авто-коммит: игнорируемые git файлы не коммитятся: {', '.join(ignored)}")
            for rel in ignored:
                pending.pop(rel, None)
            if not pending:
                return None
        repo_paths = sorted({self._repo_rel(rel) or rel for rel in pending})
        actions = sorted(set(pending.values()))
        paths = sorted(pending)
        subject = self._subject(actions, paths)
        try:
            self._git(["add", "--", *repo_paths])
            commit_args = ["commit", "-m", subject]
            if self._trailer and self._model:
                commit_args += ["-m", f"Co-authored-by: sqwidix ({self._model})"]
            commit_args += ["--", *repo_paths]
            self._git(commit_args)
            sha = self._git(["rev-parse", "--short", "HEAD"]).strip()
        except AutoCommitError as exc:
            self._emit({"ok": False, "error": str(exc), "paths": paths, "actions": actions})
            self._say(f"авто-коммит не выполнен: {exc}")
            return None
        self._ours -= set(pending)
        self._dirty -= set(pending)
        self._emit({"ok": True, "sha": sha, "paths": paths, "actions": actions,
                    "message": subject, "mode": self._mode})
        self._say(f"авто-коммит {sha}: {', '.join(paths)}")
        return sha

    def _subject(self, actions: list[str], paths: list[str]) -> str:
        action = "+".join(actions)
        listing = ", ".join(paths)
        if self._template == "auto":
            text = f"sqwidix: {action} {listing}"
        else:
            try:
                text = self._template.format(action=action, paths=listing, count=len(paths))
            except (KeyError, IndexError, ValueError):  # validated by config; never crash a finish
                text = f"sqwidix: {action} {listing}"
        return text[:MAX_MESSAGE_CHARS]

    def _emit(self, event: dict[str, Any]) -> None:
        if self._journal is not None:
            self._journal({"kind": "auto_commit", **event})

    def _say(self, text: str) -> None:
        if self._out is not None:
            self._out(text)


__all__ = ["AUTO_COMMIT_MODES", "AutoCommitError", "AutoCommitter", "GIT_TIMEOUT_S"]
