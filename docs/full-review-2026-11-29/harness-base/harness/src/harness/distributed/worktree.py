"""Worktrees materialized from SQLite so any node can resume a task.

A worktree is node-local on disk, but its content is durable in the store. On a
different node the same task materializes the exact same files from the store and
the checkpoint is read back from SQLite (the worktree copy is a local cache). This
is what makes cross-node resume possible without a shared filesystem.

Relative paths reuse the canonical ``workspace_manifest.validate_path`` rules:
no absolute paths, no ``..``, no NUL/backslash/colon, NFC/NFKC-stable. A rejected
path is an error, never a silent rewrite.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from harness.distributed.errors import StoreError, ValidationError
from harness.distributed.model import _id
from harness.distributed.store import SqliteStore
from harness.workspace_manifest import ManifestError, validate_path


def snapshot_path(path: str) -> str:
    try:
        safe = validate_path(path)
    except ManifestError:
        raise ValidationError("path:invalid") from None
    if any(part.casefold() == ".git" for part in safe.split("/")):
        raise ValidationError("path:git_metadata")
    return safe


class Workspace:
    """Materialize explicit snapshots; does not require a database connection."""

    def __init__(self, root: str | Path, git_repository: str | Path | None = None) -> None:
        self._root = Path(root).resolve()
        self._repo = None if git_repository is None else Path(git_repository).resolve()
        self._root.mkdir(parents=True, exist_ok=True)

    def path_for(self, task_id: str) -> Path:
        try:
            _id(task_id, "task_id")
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        path = self._root / task_id
        if path.is_symlink():
            raise ValidationError("path:symlink")
        return path

    def materialize(self, task_id, commit, epoch, files, checkpoint) -> Path:
        path = self.path_for(task_id)
        path.mkdir(parents=True, exist_ok=True)
        if commit is not None:
            if self._repo is None:
                raise StoreError("worktree:git_repository_required")
            if type(epoch) is not int or epoch < 1:
                raise StoreError("worktree:lease_epoch_required")
            # A fresh directory for every allocation, including retries after a
            # coordinator crash between filesystem creation and SQLite commit.
            path = Path(tempfile.mkdtemp(prefix=f"epoch-{epoch}-", dir=path))
            self._git("worktree", "add", "--detach", str(path), commit)
        for rel_path, content in files:
            target = self._safe_target(path, rel_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        if checkpoint is not None:
            self._safe_target(path, "checkpoint.json").write_text(
                json.dumps(checkpoint, ensure_ascii=False, sort_keys=True), encoding="utf-8"
            )
        return path

    @staticmethod
    def _safe_target(base: Path, rel_path: str) -> Path:
        rel_path = snapshot_path(rel_path)
        current = base
        if current.is_symlink():
            raise ValidationError("path:symlink")
        for part in rel_path.split("/"):
            current = current / part
            if current.is_symlink():
                raise ValidationError("path:symlink")
        return current

    def _git(self, *args: str) -> None:
        try:
            subprocess.run(
                ["git", "-C", str(self._repo), "-c", "core.hooksPath=" + os.devnull, *args],
                check=True, capture_output=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise StoreError("worktree:git_checkout_failed") from exc


class WorktreeManager(Workspace):
    def __init__(self, store: SqliteStore, root: str | Path, *, node_id: str,
                 git_repository: str | Path | None = None) -> None:
        if not isinstance(node_id, str) or not node_id:
            raise ValidationError("node_id:invalid")
        super().__init__(root, git_repository)
        self._store = store
        self.node_id = node_id

    def materialize(self, task_id: str, *, now: float = 0.0, epoch: int | None = None) -> Path:
        return super().materialize(
            task_id, self._store.require_task(task_id).spec.git_commit, epoch,
            ((path, data) for path, data, _ in self._store.list_worktree_files(task_id)),
            self._store.read_checkpoint(task_id),
        )

    def write_file(self, task_id: str, rel_path: str, content: str | bytes, *,
                   now: float = 0.0, workspace: Path | None = None) -> str:
        safe = snapshot_path(rel_path)
        data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        path = self.path_for(task_id) if workspace is None else workspace
        target = self._safe_target(path, safe)
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as file:
            tmp = Path(file.name)
            try:
                file.write(data)
                file.close()
                os.replace(tmp, target)
            finally:
                tmp.unlink(missing_ok=True)
        return self._store.put_worktree_file(task_id, safe, data, now=now)

    def read_file(self, task_id: str, rel_path: str) -> bytes:
        try:
            safe = validate_path(rel_path)
        except ManifestError:
            raise ValidationError("path:invalid") from None
        data = self._store.get_worktree_file(task_id, safe)
        if data is None:
            raise ValidationError("path:not_found")
        return data

    def snapshot(self, task_id: str) -> dict[str, str]:
        return {rel_path: sha for rel_path, _content, sha in self._store.list_worktree_files(task_id)}

    def cleanup(self, task_id: str) -> None:
        """Remove the local cache and the durable snapshot (used on explicit task cleanup)."""
        path = self.path_for(task_id)
        if self._store.require_task(task_id).spec.git_commit is not None:
            raise StoreError("worktree:remove_git_worktrees_explicitly")
        self._store.delete_worktree_files(task_id)
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
