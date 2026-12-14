"""Consolidated shared bare-ish shadow git store for cycle snapshots (H08-S03-06).

Deduplicates git `objects/` across projects and worktrees using an isolated
bare-ish `GIT_DIR`, a per-call private `0600` `GIT_INDEX_FILE`, and full
sanitization of inherited `GIT_*` environment variables with `SAFE_GIT_FLAGS`.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .atomic_write import safe_unlink
from .port import ToolError
from .secret_paths import is_vcs_or_config_path

SAFE_GIT_FLAGS: tuple[str, ...] = ("-c", "core.fsmonitor=false", "-c", "core.quotePath=false")
SHADOW_REF_PREFIX = "refs/sqwidix/snapshots"
SHADOW_MODES: frozenset[str] = frozenset({"simple", "advanced"})
DEFAULT_ORPHAN_REF_RETENTION_S = 7 * 86400

_GIT_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")
_REF_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_SHADOW_AUTHOR_NAME = "sqwidix-shadow"
_SHADOW_AUTHOR_EMAIL = "shadow@sqwidix.local"


def _validate_ref_segment(value: str, name: str) -> str:
    if not isinstance(value, str) or not _REF_SEGMENT_RE.fullmatch(value) or ".." in value:
        raise ToolError(f"invalid shadow git {name}: {value!r}")
    return value


def sanitize_git_env(
    base_env: Mapping[str, str] | None = None,
    *,
    git_dir: Path | str,
    work_tree: Path | str | None = None,
    index_file: Path | str | None = None,
    commit_timestamp: int | None = None,
) -> dict[str, str]:
    """Strip ALL inherited `GIT_*` env vars and inject isolated shadow git bindings."""
    source = os.environ if base_env is None else base_env
    cleaned: dict[str, str] = {
        str(k): str(v)
        for k, v in source.items()
        if not str(k).upper().startswith("GIT_")
    }
    cleaned["GIT_DIR"] = str(git_dir)
    cleaned["GIT_TERMINAL_PROMPT"] = "0"
    cleaned["GIT_CONFIG_NOSYSTEM"] = "1"
    cleaned["GIT_CONFIG_GLOBAL"] = os.devnull
    if work_tree is not None:
        cleaned["GIT_WORK_TREE"] = str(work_tree)
    if index_file is not None:
        cleaned["GIT_INDEX_FILE"] = str(index_file)
    if commit_timestamp is not None:
        ts_str = f"{int(commit_timestamp)} +0000"
        cleaned["GIT_AUTHOR_NAME"] = _SHADOW_AUTHOR_NAME
        cleaned["GIT_AUTHOR_EMAIL"] = _SHADOW_AUTHOR_EMAIL
        cleaned["GIT_AUTHOR_DATE"] = ts_str
        cleaned["GIT_COMMITTER_NAME"] = _SHADOW_AUTHOR_NAME
        cleaned["GIT_COMMITTER_EMAIL"] = _SHADOW_AUTHOR_EMAIL
        cleaned["GIT_COMMITTER_DATE"] = ts_str
    return cleaned


def build_shadow_git_command(args: Sequence[str], *, git_bin: str = "git") -> list[str]:
    """Build a git argv with forced `SAFE_GIT_FLAGS` (`fsmonitor=false`, `quotePath=false`)."""
    cleaned = [str(a) for a in args]
    if cleaned and os.path.basename(cleaned[0]) == "git":
        git_bin = cleaned[0]
        cleaned = cleaned[1:]
    return [git_bin, *SAFE_GIT_FLAGS, *cleaned]


def project_key_for_workspace(workspace: Path | str) -> str:
    """Return a stable, ref-safe project key derived from the canonical workspace path."""
    real_ws = os.path.realpath(str(workspace))
    return hashlib.sha256(real_ws.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class ShadowSnapshotRef:
    """Metadata for a snapshot stored in the consolidated shared shadow git store."""

    ref_name: str
    commit_sha: str
    tree_sha: str
    project_key: str
    session_id: str
    snapshot_id: str
    mode: str
    workspace: str
    created_at: float
    index_file_mode: int = 0o600

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref_name": self.ref_name,
            "commit_sha": self.commit_sha,
            "tree_sha": self.tree_sha,
            "project_key": self.project_key,
            "session_id": self.session_id,
            "snapshot_id": self.snapshot_id,
            "mode": self.mode,
            "workspace": self.workspace,
            "created_at": self.created_at,
            "index_file_mode": self.index_file_mode,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ShadowSnapshotRef:
        commit_sha = str(data.get("commit_sha") or "")
        tree_sha = str(data.get("tree_sha") or "")
        if not _GIT_SHA_RE.fullmatch(commit_sha) or not _GIT_SHA_RE.fullmatch(tree_sha):
            raise ToolError("invalid shadow snapshot commit or tree sha")
        mode = str(data.get("mode") or "simple")
        if mode not in SHADOW_MODES:
            raise ToolError(f"invalid shadow snapshot mode: {mode!r}")
        return cls(
            ref_name=str(data.get("ref_name") or ""),
            commit_sha=commit_sha,
            tree_sha=tree_sha,
            project_key=str(data.get("project_key") or ""),
            session_id=str(data.get("session_id") or ""),
            snapshot_id=str(data.get("snapshot_id") or ""),
            mode=mode,
            workspace=str(data.get("workspace") or ""),
            created_at=float(data.get("created_at") or 0.0),
            index_file_mode=int(data.get("index_file_mode", 0o600)),
        )


@dataclass(frozen=True)
class PruneOrphanRefsResult:
    """Summary of an orphan ref pruning pass over a `ShadowGitStore`."""

    pruned_refs: tuple[str, ...]
    kept_active_refs: tuple[str, ...]
    kept_recent_refs: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "pruned_refs": list(self.pruned_refs),
            "kept_active_refs": list(self.kept_active_refs),
            "kept_recent_refs": list(self.kept_recent_refs),
        }


def _assert_no_symlink_path(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ToolError(f"{label} must not be a symlink: {path}")
    abs_path = Path(os.path.abspath(path))
    if abs_path.exists() and abs_path.resolve() != abs_path:
        raise ToolError(f"{label} must not traverse symlinks: {path}")


def _make_private_index_path(
    *,
    workspace: Path,
    store_dir: Path,
    temp_dir: Path | str | None = None,
) -> tuple[Path, Path]:
    """Create a private `0700` temp directory outside `workspace` and `store_dir` for `GIT_INDEX_FILE`."""
    base_dir: str | None = None
    if temp_dir is not None:
        base = Path(os.path.abspath(temp_dir))
        _assert_no_symlink_path(base, "temporary index directory")
        if base.is_relative_to(workspace) or base.is_relative_to(store_dir):
            raise ToolError("private GIT_INDEX_FILE directory must be outside workspace and shadow store")
        base.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(base, 0o700)
        base_dir = str(base)
    priv_dir = Path(tempfile.mkdtemp(prefix="sqwidix-shadow-idx-", dir=base_dir))
    os.chmod(priv_dir, 0o700)
    index_path = priv_dir / "index"
    return priv_dir, index_path


def _harden_index_file(index_path: Path) -> int:
    if index_path.exists() and not index_path.is_symlink():
        os.chmod(index_path, 0o600)
        return stat.S_IMODE(os.lstat(index_path).st_mode) & 0o777
    return 0o600


class ShadowGitStore:
    """Single shared bare-ish shadow git repository consolidating `simple` and `advanced` snapshots."""

    def __init__(self, store_dir: Path | str) -> None:
        raw = Path(os.path.abspath(store_dir))
        _assert_no_symlink_path(raw, "shadow git store")
        self._store_dir = raw

    @property
    def store_dir(self) -> Path:
        return self._store_dir

    @property
    def objects_dir(self) -> Path:
        return self._store_dir / "objects"

    def _run_git(
        self,
        args: Sequence[str],
        *,
        cwd: Path | str,
        work_tree: Path | str | None = None,
        index_file: Path | str | None = None,
        commit_timestamp: int | None = None,
        base_env: Mapping[str, str] | None = None,
        timeout: float = 30.0,
        runner: Callable[..., Any] = subprocess.run,
    ) -> subprocess.CompletedProcess[str]:
        cmd = build_shadow_git_command(args)
        env = sanitize_git_env(
            base_env,
            git_dir=self._store_dir,
            work_tree=work_tree,
            index_file=index_file,
            commit_timestamp=commit_timestamp,
        )
        return runner(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=env,
        )

    def ensure_initialized(
        self,
        *,
        base_env: Mapping[str, str] | None = None,
        timeout: float = 30.0,
        runner: Callable[..., Any] = subprocess.run,
    ) -> Path:
        """Initialize the shared bare-ish shadow git directory with `0700` permissions."""
        _assert_no_symlink_path(self._store_dir, "shadow git store")
        self._store_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(self._store_dir, 0o700)
        if not (self._store_dir / "HEAD").is_file() or not self.objects_dir.is_dir():
            res = self._run_git(
                ["init", "--bare", "--quiet", str(self._store_dir)],
                cwd=self._store_dir,
                base_env=base_env,
                timeout=timeout,
                runner=runner,
            )
            if res.returncode != 0:
                detail = (res.stderr or res.stdout or "").strip()
                raise ToolError(f"failed to initialize shadow git store: {detail}")
            os.chmod(self._store_dir, 0o700)
        return self._store_dir

    def _build_ref_name(self, project_key: str, session_id: str, snapshot_id: str) -> str:
        return f"{SHADOW_REF_PREFIX}/{project_key}/{session_id}/{snapshot_id}"

    def _latest_session_commit(
        self,
        project_key: str,
        session_id: str,
        *,
        base_env: Mapping[str, str] | None = None,
        timeout: float = 30.0,
        runner: Callable[..., Any] = subprocess.run,
    ) -> str | None:
        prefix = f"{SHADOW_REF_PREFIX}/{project_key}/{session_id}"
        res = self._run_git(
            ["for-each-ref", "--sort=-committerdate", "--count=1", "--format=%(objectname)", prefix],
            cwd=self._store_dir,
            base_env=base_env,
            timeout=timeout,
            runner=runner,
        )
        if res.returncode != 0:
            return None
        sha = res.stdout.strip()
        return sha if _GIT_SHA_RE.fullmatch(sha) else None

    def capture_snapshot(
        self,
        workspace: Path | str,
        *,
        session_id: str,
        snapshot_id: str | None = None,
        mode: str = "simple",
        parent_commit: str | None = None,
        message: str | None = None,
        created_at: float | None = None,
        temp_dir: Path | str | None = None,
        base_env: Mapping[str, str] | None = None,
        timeout: float = 30.0,
        runner: Callable[..., Any] = subprocess.run,
    ) -> ShadowSnapshotRef:
        """Capture `workspace` into the shared shadow git store (`simple` or `advanced` mode)."""
        if mode not in SHADOW_MODES:
            raise ToolError(f"unsupported shadow snapshot mode: {mode!r}")
        valid_session = _validate_ref_segment(session_id, "session_id")
        valid_snap = _validate_ref_segment(
            snapshot_id or f"snap-{uuid.uuid4().hex[:12]}",
            "snapshot_id",
        )
        ws = Path(workspace).resolve(strict=True)
        if not ws.is_dir():
            raise ToolError(f"snapshot workspace is not a directory: {workspace}")
        if self._store_dir.is_relative_to(ws):
            raise ToolError("shadow git store must be outside the workspace")

        self.ensure_initialized(base_env=base_env, timeout=timeout, runner=runner)
        proj_key = project_key_for_workspace(ws)
        ref_name = self._build_ref_name(proj_key, valid_session, valid_snap)
        ts = time.time() if created_at is None else float(created_at)

        priv_dir, index_path = _make_private_index_path(
            workspace=ws,
            store_dir=self._store_dir,
            temp_dir=temp_dir,
        )
        try:
            stage_res = self._run_git(
                ["add", "-A", "--", "."],
                cwd=ws,
                work_tree=ws,
                index_file=index_path,
                base_env=base_env,
                timeout=timeout,
                runner=runner,
            )
            if stage_res.returncode != 0:
                detail = (stage_res.stderr or stage_res.stdout or "").strip()
                raise ToolError(f"shadow git snapshot failed during add -A: {detail}")

            actual_mode = _harden_index_file(index_path)

            tree_res = self._run_git(
                ["write-tree"],
                cwd=ws,
                work_tree=ws,
                index_file=index_path,
                base_env=base_env,
                timeout=timeout,
                runner=runner,
            )
            if tree_res.returncode != 0:
                detail = (tree_res.stderr or tree_res.stdout or "").strip()
                raise ToolError(f"shadow git snapshot failed during write-tree: {detail}")
            tree_sha = tree_res.stdout.strip()
            if not _GIT_SHA_RE.fullmatch(tree_sha):
                raise ToolError(f"invalid tree sha returned by shadow write-tree: {tree_sha!r}")

            effective_parent = parent_commit
            if effective_parent is None and mode == "advanced":
                effective_parent = self._latest_session_commit(
                    proj_key,
                    valid_session,
                    base_env=base_env,
                    timeout=timeout,
                    runner=runner,
                )
            if effective_parent is not None and not _GIT_SHA_RE.fullmatch(effective_parent):
                raise ToolError(f"invalid parent commit sha: {effective_parent!r}")

            commit_args = ["commit-tree", tree_sha]
            if effective_parent is not None:
                commit_args.extend(["-p", effective_parent])
            commit_msg = message or f"sqwidix shadow snapshot ({mode}) session={valid_session} id={valid_snap}"
            commit_args.extend(["-m", commit_msg])

            commit_res = self._run_git(
                commit_args,
                cwd=self._store_dir,
                commit_timestamp=int(ts),
                base_env=base_env,
                timeout=timeout,
                runner=runner,
            )
            if commit_res.returncode != 0:
                detail = (commit_res.stderr or commit_res.stdout or "").strip()
                raise ToolError(f"shadow git snapshot failed during commit-tree: {detail}")
            commit_sha = commit_res.stdout.strip()
            if not _GIT_SHA_RE.fullmatch(commit_sha):
                raise ToolError(f"invalid commit sha returned by shadow commit-tree: {commit_sha!r}")

            ref_res = self._run_git(
                ["update-ref", ref_name, commit_sha],
                cwd=self._store_dir,
                base_env=base_env,
                timeout=timeout,
                runner=runner,
            )
            if ref_res.returncode != 0:
                detail = (ref_res.stderr or ref_res.stdout or "").strip()
                raise ToolError(f"shadow git snapshot failed during update-ref: {detail}")

            return ShadowSnapshotRef(
                ref_name=ref_name,
                commit_sha=commit_sha,
                tree_sha=tree_sha,
                project_key=proj_key,
                session_id=valid_session,
                snapshot_id=valid_snap,
                mode=mode,
                workspace=str(ws),
                created_at=ts,
                index_file_mode=actual_mode,
            )
        finally:
            try:
                if index_path.exists() or index_path.is_symlink():
                    index_path.unlink()
            except OSError:
                pass
            shutil.rmtree(priv_dir, ignore_errors=True)

    def restore_snapshot(
        self,
        workspace: Path | str,
        ref_or_sha: ShadowSnapshotRef | str,
        *,
        clean_extra_files: bool = False,
        temp_dir: Path | str | None = None,
        base_env: Mapping[str, str] | None = None,
        timeout: float = 30.0,
        runner: Callable[..., Any] = subprocess.run,
    ) -> tuple[str, ...]:
        """Materialize a snapshot from the shared shadow git store into `workspace`."""
        ws = Path(workspace).resolve(strict=True)
        if not ws.is_dir():
            raise ToolError(f"restore workspace is not a directory: {workspace}")
        target = ref_or_sha.tree_sha if isinstance(ref_or_sha, ShadowSnapshotRef) else str(ref_or_sha)
        if not target:
            raise ToolError("shadow snapshot target must be non-empty")

        rev_res = self._run_git(
            ["rev-parse", "--verify", f"{target}^{{tree}}"],
            cwd=self._store_dir,
            base_env=base_env,
            timeout=timeout,
            runner=runner,
        )
        if rev_res.returncode != 0:
            detail = (rev_res.stderr or rev_res.stdout or "").strip()
            raise ToolError(f"shadow git restore could not resolve target {target!r}: {detail}")
        tree_sha = rev_res.stdout.strip()

        current_paths: set[str] = set()
        if clean_extra_files:
            for cur_root, dirs, names in os.walk(ws, followlinks=False):
                dirs[:] = [d for d in dirs if d != ".git"]
                rel_dir = Path(cur_root).relative_to(ws)
                for name in names:
                    rel_file = (rel_dir / name).as_posix() if str(rel_dir) != "." else name
                    if not is_vcs_or_config_path(rel_file):
                        current_paths.add(rel_file)

        priv_dir, index_path = _make_private_index_path(
            workspace=ws,
            store_dir=self._store_dir,
            temp_dir=temp_dir,
        )
        try:
            rt_res = self._run_git(
                ["read-tree", tree_sha],
                cwd=ws,
                work_tree=ws,
                index_file=index_path,
                base_env=base_env,
                timeout=timeout,
                runner=runner,
            )
            if rt_res.returncode != 0:
                detail = (rt_res.stderr or rt_res.stdout or "").strip()
                raise ToolError(f"shadow git restore failed during read-tree: {detail}")
            _harden_index_file(index_path)

            co_res = self._run_git(
                ["checkout-index", "-a", "-f"],
                cwd=ws,
                work_tree=ws,
                index_file=index_path,
                base_env=base_env,
                timeout=timeout,
                runner=runner,
            )
            if co_res.returncode != 0:
                detail = (co_res.stderr or co_res.stdout or "").strip()
                raise ToolError(f"shadow git restore failed during checkout-index: {detail}")

            ls_res = self._run_git(
                ["ls-tree", "-r", "--name-only", tree_sha],
                cwd=self._store_dir,
                base_env=base_env,
                timeout=timeout,
                runner=runner,
            )
            target_paths = {line for line in ls_res.stdout.splitlines() if line} if ls_res.returncode == 0 else set()
            touched = set(target_paths)
            if clean_extra_files:
                for rel in sorted(current_paths - target_paths):
                    if is_vcs_or_config_path(rel):
                        continue
                    try:
                        safe_unlink(ws, rel)
                        touched.add(rel)
                    except (ToolError, OSError):
                        pass
            return tuple(sorted(touched))
        finally:
            try:
                if index_path.exists() or index_path.is_symlink():
                    index_path.unlink()
            except OSError:
                pass
            shutil.rmtree(priv_dir, ignore_errors=True)

    def list_refs(
        self,
        *,
        prefix: str = SHADOW_REF_PREFIX,
        base_env: Mapping[str, str] | None = None,
        timeout: float = 30.0,
        runner: Callable[..., Any] = subprocess.run,
    ) -> list[tuple[str, str, float]]:
        """List shadow refs as `(ref_name, commit_sha, committer_unix_ts)` tuples."""
        if not (self._store_dir / "HEAD").is_file():
            return []
        res = self._run_git(
            ["for-each-ref", "--format=%(refname)\t%(objectname)\t%(committerdate:unix)", prefix],
            cwd=self._store_dir,
            base_env=base_env,
            timeout=timeout,
            runner=runner,
        )
        if res.returncode != 0:
            return []
        out: list[tuple[str, str, float]] = []
        for line in res.stdout.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) != 3:
                continue
            ref_name, sha, ts_raw = parts
            try:
                ts = float(ts_raw)
            except ValueError:
                ts = 0.0
            out.append((ref_name, sha, ts))
        return out

    def prune_orphan_refs(
        self,
        *,
        active_session_ids: Iterable[str] = (),
        active_refs: Iterable[str] = (),
        max_age_s: float = DEFAULT_ORPHAN_REF_RETENTION_S,
        now: float | None = None,
        run_gc: bool = False,
        base_env: Mapping[str, str] | None = None,
        timeout: float = 30.0,
        runner: Callable[..., Any] = subprocess.run,
    ) -> PruneOrphanRefsResult:
        """Remove stale orphan refs older than `max_age_s` without touching active session refs."""
        if max_age_s < 0:
            raise ToolError("max_age_s must be non-negative")
        now_ts = time.time() if now is None else float(now)
        active_sessions = {str(s) for s in active_session_ids if str(s)}
        pinned_refs = {str(r) for r in active_refs if str(r)}

        pruned: list[str] = []
        kept_active: list[str] = []
        kept_recent: list[str] = []

        for ref_name, _sha, ref_ts in self.list_refs(base_env=base_env, timeout=timeout, runner=runner):
            # Expected format: refs/sqwidix/snapshots/<project_key>/<session_id>/<snapshot_id>
            suffix = ref_name[len(SHADOW_REF_PREFIX) + 1 :] if ref_name.startswith(f"{SHADOW_REF_PREFIX}/") else ""
            parts = suffix.split("/")
            session_id = parts[1] if len(parts) >= 3 else ""

            if ref_name in pinned_refs or (session_id and session_id in active_sessions):
                kept_active.append(ref_name)
                continue

            age = now_ts - ref_ts
            if age <= max_age_s:
                kept_recent.append(ref_name)
                continue

            del_res = self._run_git(
                ["update-ref", "-d", ref_name],
                cwd=self._store_dir,
                base_env=base_env,
                timeout=timeout,
                runner=runner,
            )
            if del_res.returncode == 0:
                pruned.append(ref_name)

        if run_gc and pruned:
            self._run_git(
                ["gc", "--prune=now", "--quiet"],
                cwd=self._store_dir,
                base_env=base_env,
                timeout=timeout,
                runner=runner,
            )

        return PruneOrphanRefsResult(
            pruned_refs=tuple(sorted(pruned)),
            kept_active_refs=tuple(sorted(kept_active)),
            kept_recent_refs=tuple(sorted(kept_recent)),
        )


def prune_orphan_refs(
    store_dir: Path | str,
    *,
    active_session_ids: Iterable[str] = (),
    active_refs: Iterable[str] = (),
    max_age_s: float = DEFAULT_ORPHAN_REF_RETENTION_S,
    now: float | None = None,
    run_gc: bool = False,
    base_env: Mapping[str, str] | None = None,
    timeout: float = 30.0,
    runner: Callable[..., Any] = subprocess.run,
) -> PruneOrphanRefsResult:
    """Convenience wrapper to prune orphan shadow refs in `store_dir`."""
    return ShadowGitStore(store_dir).prune_orphan_refs(
        active_session_ids=active_session_ids,
        active_refs=active_refs,
        max_age_s=max_age_s,
        now=now,
        run_gc=run_gc,
        base_env=base_env,
        timeout=timeout,
        runner=runner,
    )


__all__ = [
    "DEFAULT_ORPHAN_REF_RETENTION_S",
    "PruneOrphanRefsResult",
    "SAFE_GIT_FLAGS",
    "SHADOW_MODES",
    "SHADOW_REF_PREFIX",
    "ShadowGitStore",
    "ShadowSnapshotRef",
    "build_shadow_git_command",
    "project_key_for_workspace",
    "prune_orphan_refs",
    "sanitize_git_env",
]
