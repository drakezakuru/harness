"""Immutable, complete reviewer inputs backed by an owned git worktree.

The artifact consists of ``envelope.json``, ``body.json`` and optionally
``tail.json``.  Every byte is covered by an explicit length and SHA-256.  There
is deliberately no "read up to N" or maximum-diff success path.  The builder
report and the candidate bytes are sealed, then made read-only; repair creates a
new candidate and preserves the original body as well as a separate full tail.
"""
from __future__ import annotations

import base64
import contextvars
import hashlib
import json
import os
import re
import selectors
import signal
import stat
import subprocess
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Mapping

from .atomic_write import atomic_write_text, safe_open_read_bytes
from .nextgen_review_models import IDENTITY, ReviewError, canonical, mapping, safe_id


@dataclass(frozen=True)
class ChildExitObservation:
    termination_proof: str
    reason: str = ""
    pid: int = 0


class OwnedChild:
    """Owned child PGID with bounded escalation and explicit group-exit proof."""

    def __init__(self, process: subprocess.Popen[bytes], *, signal_group: Any = None,
                 group_probe: Any = None):
        self.process = process
        self._signal_group = signal_group or os.killpg
        self._group_probe = group_probe or os.killpg
        if os.name != "posix" or type(process.pid) is not int or process.pid <= 1:
            raise ReviewError("child_ownership_invalid")
        # Keep the spawn-proven PGID even after the leader is reaped. Looking
        # up the exited leader later is neither a group-ownership nor liveness
        # check: descendants can outlive it, and IDs may eventually be reused.
        self.pgid = process.pid
        if not self.exited():
            try:
                if os.getpgid(self.pgid) != self.pgid:
                    raise ReviewError("child_process_group_unowned")
            except OSError as exc:
                raise ReviewError("child_ownership_unknown") from exc

    def exited(self) -> bool:
        if self.process.poll() is None:
            return False
        try:
            self.process.wait(timeout=0)
        except (OSError, subprocess.SubprocessError, ChildProcessError):
            return False
        return self.process.returncode is not None

    def _group_empty(self) -> bool:
        """ESRCH for the exact owned PGID is empty; other access is UNKNOWN."""
        try:
            self._group_probe(self.pgid, 0)
        except ProcessLookupError:
            return True
        except OSError as exc:
            raise ReviewError("termination_membership_unconfirmed") from exc
        return False

    def wait(self, seconds: float) -> int | None:
        if self.exited():
            return self.process.returncode
        try:
            return self.process.wait(timeout=max(0.0, seconds))
        except subprocess.TimeoutExpired:
            return None
        except (OSError, ChildProcessError) as exc:
            raise ReviewError("child_exit_unconfirmed") from exc

    def _signal(self, sig: signal.Signals) -> bool:
        try:
            self._signal_group(self.pgid, sig)
            return True
        except ProcessLookupError:
            # The group disappeared between its liveness probe and signal.
            return self._group_empty()
        except (OSError, ReviewError):
            return False

    def _wait_group_exit(self, seconds: float) -> bool:
        end = time.monotonic() + max(0.0, seconds)
        while True:
            if self.exited() and self._group_empty():
                return True
            left = end - time.monotonic()
            if left <= 0:
                return False
            self.wait(min(0.025, left))

    @classmethod
    def _from_new_session(cls, process: subprocess.Popen[bytes], *, signal_group: Any = None,
                          group_probe: Any = None) -> "OwnedChild":
        """Capture a spawn-proven group without looking up a possibly reaped leader.

        This is strictly for a child just created with start_new_session=True.
        The caller must still hold the real Popen object and its exact PID/PGID.
        """
        if os.name != "posix" or type(process.pid) is not int or process.pid <= 1:
            raise ReviewError("child_ownership_invalid")
        self = cls.__new__(cls)
        self.process = process
        self.pgid = process.pid
        self._signal_group = signal_group or os.killpg
        self._group_probe = group_probe or os.killpg
        return self

    def terminate(self) -> ChildExitObservation:
        """Return proof only after leader reap AND observed owned-PGID emptiness."""
        try:
            if self._wait_group_exit(0):
                return ChildExitObservation("wait_exit_proof", pid=self.process.pid)
            # A live/reaped leader alone never bypasses this loop: a surviving
            # descendant still targets the exact captured group, never a guessed one.
            for sig, grace in ((signal.SIGTERM, 0.5), (signal.SIGKILL, 0.5)):
                if not self._signal(sig):
                    return ChildExitObservation("unknown", "termination_signal_unconfirmed", self.process.pid)
                if self._wait_group_exit(grace):
                    return ChildExitObservation("wait_exit_proof", pid=self.process.pid)
        except ReviewError as exc:
            if exc.code in {"termination_membership_unconfirmed", "child_exit_unconfirmed", "child_process_group_unowned"}:
                return ChildExitObservation("unknown", exc.code, self.process.pid)
            raise
        return ChildExitObservation("unknown", "termination_reap_unconfirmed", self.process.pid)
from .port import ToolError
from .safety import contains_secret
from .secret_paths import is_secret_read_denied
from .workspace_manifest import validate_path
from .zone_merge import scan_diff_for_secrets

FORMAT = "nextgen.candidate-artifact.v1"
TAIL_FORMAT = "nextgen.repair-tail.v1"
MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
MAX_GIT_BYTES = 16 * 1024 * 1024
_GIT_VAR = re.compile(r"^GIT_")


def _private_capture(path: Path, name: str) -> BinaryIO:
    """Create one private raw-child stream before exposing it to the child.

    O_EXCL rejects links and replacements. fchmod makes the requirement exact,
    rather than relying on the caller's potentially permissive umask.
    """
    if name not in {"stdout", "stderr", "builder.stdout", "builder.stderr"}:
        raise ReviewError("child_capture_invalid")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path / name, flags, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        return os.fdopen(descriptor, "wb")
    except BaseException:
        os.close(descriptor)
        raise
_runtime_deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar("nextgen_executor_deadline", default=None)
_runtime_clock: contextvars.ContextVar[Any] = contextvars.ContextVar("nextgen_executor_clock", default=time.monotonic)


def _deadline_checkpoint() -> None:
    deadline = _runtime_deadline.get()
    if deadline is not None and _runtime_clock.get()() >= deadline:
        raise ReviewError("executor_deadline_exceeded")


@contextmanager
def deadline_scope(deadline: float, clock: Any = time.monotonic):
    token_deadline = _runtime_deadline.set(deadline)
    token_clock = _runtime_clock.set(clock)
    try:
        yield
    finally:
        _runtime_clock.reset(token_clock)
        _runtime_deadline.reset(token_deadline)


def assert_reviewable_text(value: str, *, code: str = "secret_content_unreviewable") -> None:
    """Never promote recognized secret contents into persistent review evidence.

    This is a conservative detector, not a certification that arbitrary bytes are
    secret-free. Invalid encodings and detector failures are also unreviewable.
    """
    if len(value.encode("utf-8")) > MAX_ARTIFACT_BYTES:
        raise ReviewError("artifact_text_unreviewable")
    # Avoid millions of Python-level category lookups for ordinary printable
    # stdout. ASCII controls/newlines and all non-ASCII text retain the exact
    # explicit Unicode-category rule below.
    if not (value.isascii() and value.isprintable()) \
            and any(unicodedata.category(char) in {"Cc", "Cf"} and char not in "\n\r\t" for char in value):
        raise ReviewError("unicode_control_unreviewable", status="rejected")
    try:
        if contains_secret(value):
            raise ReviewError(code, status="rejected")
    except ReviewError:
        raise
    except Exception as exc:
        raise ReviewError("secret_detection_failed") from exc


def assert_reviewable_bytes(value: bytes) -> None:
    try:
        text = value.decode("utf-8", errors="strict")
    except UnicodeError as exc:
        raise ReviewError("artifact_encoding_unreviewable") from exc
    assert_reviewable_text(text)


def assert_reviewable_diff(value: bytes) -> None:
    """Check all newly added diff lines; deleted/context lines are not new input.

    Changed file bytes are checked independently, including binary files.
    """
    try:
        text = value.decode("utf-8", errors="strict")
    except UnicodeError as exc:
        raise ReviewError("artifact_encoding_unreviewable") from exc
    added = [line[1:] for line in text.splitlines() if line.startswith("+") and not line.startswith("+++")]
    for line in added:
        assert_reviewable_text(line)
    approved, _reason = scan_diff_for_secrets(text)
    if not approved:
        raise ReviewError("secret_content_unreviewable", status="rejected")


def assert_reviewable_candidate_bytes(value: bytes) -> None:
    """Scan regular candidate bytes, including data hidden by binary git deltas."""
    if len(value) > MAX_ARTIFACT_BYTES:
        raise ReviewError("artifact_text_unreviewable")
    try:
        # Raw bytes catch strings split or concealed by a binary delta. A truly
        # non-UTF-8 blob is still scanned; valid Unicode also gets control checks.
        try:
            text = value.decode("utf-8", errors="strict")
        except UnicodeError:
            text = value.decode("utf-8", errors="surrogateescape")
        else:
            assert_reviewable_text(text)
        if contains_secret(text):
            raise ReviewError("secret_content_unreviewable", status="rejected")
    except ReviewError:
        raise
    except Exception as exc:
        raise ReviewError("secret_detection_failed") from exc


def _env() -> dict[str, str]:
    # A candidate cannot provide git configuration, hooks, attributes or env
    # switches that cause a different program to inspect the repository.
    result = {key: value for key, value in os.environ.items() if not _GIT_VAR.match(key)}
    for key in ("SSH_AUTH_SOCK", "SSH_ASKPASS", "GIT_ASKPASS", "AWS_SECRET_ACCESS_KEY", "OPENAI_API_KEY"):
        result.pop(key, None)
    result.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                   "GIT_CONFIG_SYSTEM": os.devnull, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0",
                   "LC_ALL": "C"})
    return result


_CAPTURE_NEW_SESSION = OwnedChild._from_new_session


def _finalize_spawned_child(process: subprocess.Popen[bytes], *, factory: Any = None,
                          owner: Any = None, signal_group: Any = None,
                          group_probe: Any = None) -> ChildExitObservation:
    """Finalize a fresh new-session child even when its ownership wrapper fails.

    A primary constructor/termination exception never establishes safety. The
    fallback uses only this spawn's captured PGID, never a guessed or ambient
    group. If fallback proof succeeds, retain the original failure; otherwise
    return typed UNKNOWN so callers can retain ownership/liveness evidence.
    """
    primary_error: Exception | None = None
    kwargs = {name: value for name, value in (("signal_group", signal_group),
                                             ("group_probe", group_probe)) if value is not None}
    try:
        child = owner if owner is not None else (OwnedChild if factory is None else factory)(process, **kwargs)
        return child.terminate()
    except Exception as exc:
        primary_error = exc
    try:
        proof = _CAPTURE_NEW_SESSION(process, signal_group=signal_group,
                                     group_probe=group_probe).terminate()
    except Exception as exc:
        reason = exc.code if isinstance(exc, ReviewError) and IDENTITY.fullmatch(exc.code) \
            else "termination_unconfirmed"
        return ChildExitObservation("unknown", reason,
                                    process.pid if type(process.pid) is int else 0)
    if proof.termination_proof == "wait_exit_proof" and primary_error is not None:
        raise primary_error
    return proof


def _bounded_git(root: Path, args: tuple[str, ...], timeout: float) -> subprocess.CompletedProcess[bytes]:
    """Capture git with real output and caller-deadline bounds."""
    _deadline_checkpoint()
    clock = _runtime_clock.get()
    deadline = _runtime_deadline.get()
    if deadline is not None:
        timeout = min(timeout, max(0.0, deadline - clock()))
        if timeout <= 0:
            raise ReviewError("executor_deadline_exceeded")
    argv = ["git", "--no-optional-locks", "-c", "core.hooksPath=" + os.devnull, "-C", str(root), *args]
    proc: subprocess.Popen[bytes] | None = None
    selector = selectors.DefaultSelector()
    streams: dict[Any, bytearray] = {}
    end = time.monotonic() + timeout
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                shell=False, env=_env(), start_new_session=True)
        assert proc.stdout is not None and proc.stderr is not None
        streams = {proc.stdout: bytearray(), proc.stderr: bytearray()}
        open_streams = set(streams)
        for stream in streams:
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ)
        while open_streams:
            if time.monotonic() >= end:
                raise ReviewError("git_timeout")
            if len(streams[proc.stdout]) > MAX_GIT_BYTES:
                raise ReviewError("git_output_exceeded")
            for key, _event in selector.select(min(0.1, max(0.0, end - time.monotonic()))):
                stream = key.fileobj
                block = os.read(stream.fileno(), 64 * 1024)
                if block:
                    streams[stream].extend(block)
                    if stream is proc.stderr and len(streams[stream]) > 64 * 1024:
                        raise ReviewError("git_error_output_exceeded")
                else:
                    selector.unregister(stream)
                    stream.close()
                    open_streams.remove(stream)
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise ReviewError("git_timeout")
        code = proc.wait(timeout=remaining)
        _deadline_checkpoint()
        return subprocess.CompletedProcess(argv, code, bytes(streams[proc.stdout]), bytes(streams[proc.stderr]))
    except ReviewError:
        raise
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ReviewError("git_unavailable") from exc
    finally:
        selector.close()
        for stream in streams:
            stream.close()
        if proc is not None:
            # A constructor/apply failure still gets a bounded stop using the
            # spawn-owned PGID; unsafe finalization never returns git success.
            observation = _finalize_spawned_child(proc)
            if observation.termination_proof != "wait_exit_proof":
                raise ReviewError("git_termination_unconfirmed")


def _git(root: Path, *args: str, timeout: float = 15.0, text: bool = False) -> Any:
    proc = _bounded_git(root, args, timeout)
    if proc.returncode != 0:
        raise ReviewError("git_validation_failed")
    if len(proc.stdout) > MAX_GIT_BYTES:
        raise ReviewError("git_output_exceeded")
    if text:
        try:
            return proc.stdout.decode("utf-8", errors="strict")
        except UnicodeError as exc:
            raise ReviewError("git_output_encoding") from exc
    return proc.stdout


def _read_file_bounded(path: Path) -> bytes:
    """Dirfd + O_NOFOLLOW read; the vetted primitive walks every parent."""
    _deadline_checkpoint()
    try:
        raw, _digest, info = safe_open_read_bytes(path.parent, path.name, max_bytes=MAX_ARTIFACT_BYTES)
    except (OSError, ToolError) as exc:
        raise ReviewError("artifact_unreadable") from exc
    if len(raw) > MAX_ARTIFACT_BYTES or len(raw) != info.st_size:
        raise ReviewError("artifact_truncated_or_changed")
    _deadline_checkpoint()
    return raw


def sha_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _commit(root: Path, reference: str) -> str:
    if not isinstance(reference, str) or (reference != "HEAD" and re.fullmatch(r"[0-9a-f]{40}", reference) is None):
        raise ReviewError("missing_sha")
    result = _bounded_git(root, ("rev-parse", "--verify", reference + "^{commit}"), 5.0)
    if result.returncode != 0:
        raise ReviewError("missing_sha", status="rejected")
    resolved = result.stdout.decode("ascii").strip()
    if re.fullmatch(r"[0-9a-f]{40}", resolved) is None:
        raise ReviewError("missing_sha")
    return resolved


def _registered(root: Path, candidate: Path) -> tuple[str, str]:
    _deadline_checkpoint()
    if candidate.is_symlink() or not candidate.is_dir():
        raise ReviewError("foreign_candidate_path")
    registrations = _git(root, "worktree", "list", "--porcelain", text=True).splitlines()
    current: str | None = None
    gitdir = ""
    linked = False
    for line in registrations:
        if line.startswith("worktree "):
            current = line[9:]
            if Path(current).resolve() == candidate.resolve():
                linked = True
        elif linked and line.startswith("gitdir "):
            gitdir = line[7:]
            break
    if not linked or not (candidate / ".git").is_file():
        raise ReviewError("candidate_not_registered")
    if not gitdir:
        gitdir = _git(candidate, "rev-parse", "--path-format=absolute", "--git-dir", text=True).strip()
    common = _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir", text=True).strip()
    common_path = Path(common)
    if not common_path.is_absolute():
        common_path = root / common_path
    gitdir_path = Path(gitdir).resolve(strict=True)
    common_path = common_path.resolve(strict=True)
    if gitdir_path.parent != common_path / "worktrees" or gitdir_path == common_path:
        raise ReviewError("foreign_candidate_path")
    return str(gitdir_path), str(common_path)


def _status(root: Path) -> None:
    # Matching mode makes ignored helpers visible (including added-line ignores).
    # Any untracked or ignored file invalidates evidence; never share-clean it.
    if _git(root, "status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching", text=True):
        raise ReviewError("dirty_untracked_or_ignored_candidate")


def _direct_parent(root: Path, parent_sha: str, candidate_sha: str) -> None:
    parents = _git(root, "rev-list", "--parents", "-n", "1", candidate_sha, text=True).split()[1:]
    if parents != [parent_sha]:
        raise ReviewError("candidate_must_have_exactly_one_parent")


def _tree(root: Path, candidate_sha: str) -> tuple[dict[str, Any], ...]:
    raw = _git(root, "ls-tree", "-r", "-z", candidate_sha)
    entries = []
    for item in raw.split(b"\0"):
        if not item:
            continue
        try:
            header, path_raw = item.split(b"\t", 1)
            mode, kind, oid = header.decode("ascii").split()
            path = validate_path(path_raw.decode("utf-8", errors="strict"))
        except (UnicodeError, ValueError) as exc:
            raise ReviewError("candidate_tree_invalid") from exc
        if kind != "blob" or any(part == ".git" for part in path.split("/")):
            raise ReviewError("unsupported_candidate_object")
        if is_secret_read_denied(path):
            raise ReviewError("secret_candidate_path")
        entries.append({"path": path, "git_mode": mode, "kind": kind, "blob_oid": oid})
    return tuple(entries)


def _changed_paths(root: Path, parent_sha: str, entries: tuple[dict[str, Any], ...]) -> dict[str, bool]:
    """Return changed committed paths and whether each is a newly added file.

    Compare object/mode ids, never path suffixes or lossy textual classifications.
    """
    parent = _tree(root, parent_sha)
    parent_by_path = {entry["path"]: (entry["blob_oid"], entry["git_mode"]) for entry in parent}
    return {
        entry["path"]: entry["path"] not in parent_by_path
        for entry in entries
        if parent_by_path.get(entry["path"]) != (entry["blob_oid"], entry["git_mode"])
    }


def _verify_tree(root: Path, entries: tuple[dict[str, Any], ...], candidate_sha: str, *,
                 parent_sha: str, content_paths: Mapping[str, bool], require_read_only: bool = True) -> None:
    """Verify all committed ids/bytes and review exactly newly added content."""
    actual = _tree(root, candidate_sha)
    if actual != entries:
        raise ReviewError("candidate_tree_mismatch")
    for entry in entries:
        _deadline_checkpoint()
        try:
            raw, _digest, info = safe_open_read_bytes(root, entry["path"], max_bytes=MAX_ARTIFACT_BYTES)
        except (OSError, ToolError) as exc:
            raise ReviewError("candidate_file_inaccessible") from exc
        if require_read_only and info.st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
            raise ReviewError("candidate_not_read_only")
        digest = hashlib.sha1(("blob " + str(len(raw)) + "\0").encode("ascii") + raw)
        if digest.hexdigest() != entry["blob_oid"]:
            raise ReviewError("candidate_blob_mismatch")
        if entry["path"] in content_paths:
            if content_paths[entry["path"]]:
                # New binary data cannot gain reviewability from a base85 patch.
                assert_reviewable_candidate_bytes(raw)
            else:
                # --text exposes additions that ordinary binary Git deltas hide.
                delta = _git(root, "diff", "--text", "--full-index", "--no-color",
                             "--no-ext-diff", "--no-textconv", parent_sha, candidate_sha,
                             "--", entry["path"])
                assert_reviewable_diff(delta)
    _deadline_checkpoint()


def make_read_only(root: Path) -> None:
    """Freeze only the supplied registered candidate, never a parent/foreign tree."""
    for base, directories, files in os.walk(root, topdown=True, followlinks=False):
        _deadline_checkpoint()
        directories[:] = [name for name in directories if name != ".git"]
        for name in files:
            _deadline_checkpoint()
            path = Path(base) / name
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise ReviewError("nonregular_candidate_file")
            path.chmod(0o555 if info.st_mode & stat.S_IXUSR else 0o444)
        Path(base).chmod(0o555)
    root.chmod(0o555)


@dataclass(frozen=True)
class CandidateSnapshot:
    request_id: str
    parent_sha: str
    candidate_sha: str
    tree_sha: str
    candidate_path: str
    worktree_gitdir: str
    common_git_dir: str
    files: tuple[dict[str, Any], ...]
    diff_base64: str
    builder_body: str
    untracked_policy: str = "reject_any"
    read_only: bool = True

    @classmethod
    def capture(cls, source_repository: Path, candidate_path: Path, *, request_id: str,
                parent_sha: str, candidate_sha: str | None = None, builder_body: str,
                readonly: bool = True) -> CandidateSnapshot:
        safe_id(request_id, "request_id")
        source = source_repository.resolve(strict=False)
        root = candidate_path.resolve(strict=False)
        if candidate_path.is_symlink():
            raise ReviewError("foreign_candidate_path")
        if not source.is_dir():
            raise ReviewError("source_inaccessible")
        parent = _commit(source, parent_sha)
        head = _commit(root, candidate_sha or "HEAD")
        if parent == head:
            raise ReviewError("unchanged_candidate")
        _git(source, "merge-base", "--is-ancestor", parent, head)
        _direct_parent(root, parent, head)
        gitdir, common = _registered(source, root)
        if source == root:
            raise ReviewError("foreign_candidate_path")
        _status(root)
        if _git(root, "rev-parse", "HEAD", text=True).strip() != head \
                or _git(root, "rev-parse", "--symbolic-full-name", "HEAD", text=True).strip() != "HEAD":
            raise ReviewError("candidate_head_moved")
        tree_sha = _git(root, "rev-parse", head + "^{tree}", text=True).strip()
        files = _tree(root, head)
        _verify_tree(root, files, head, parent_sha=parent,
                     content_paths=_changed_paths(root, parent, files), require_read_only=False)
        if not isinstance(builder_body, str):
            raise ReviewError("empty_builder_artifact")
        assert_reviewable_text(builder_body)

        # The full report is supplied by the trusted runner.  The patch is never
        # decoded lossily; reviewers receive both escaped text and exact base64.
        diff = _git(root, "diff", "--binary", "--full-index", "--no-color", "--no-ext-diff", "--no-textconv", parent, head)
        assert_reviewable_diff(diff)
        if readonly:
            make_read_only(root)
        content_paths = _changed_paths(root, parent, files)
        _verify_tree(root, files, head, parent_sha=parent, content_paths=content_paths)
        _deadline_checkpoint()
        return cls(request_id=request_id, parent_sha=parent, candidate_sha=head, tree_sha=tree_sha,
                   candidate_path=str(root), worktree_gitdir=gitdir, common_git_dir=common,
                   files=files, diff_base64=base64.b64encode(diff).decode("ascii"), builder_body=builder_body,
                   read_only=readonly)

    def as_dict(self) -> dict[str, Any]:
        return {"format": "nextgen.candidate-snapshot.v1", **asdict(self), "files": list(self.files)}

    @classmethod
    def parse(cls, value: Any) -> CandidateSnapshot:
        obj = mapping(value, {"format", "request_id", "parent_sha", "candidate_sha", "tree_sha", "candidate_path",
                              "worktree_gitdir", "common_git_dir", "files", "diff_base64", "builder_body",
                              "untracked_policy", "read_only"}, "snapshot")
        if obj.pop("format") != "nextgen.candidate-snapshot.v1" or not isinstance(obj["files"], list):
            raise ReviewError("snapshot_format")
        obj["files"] = validate_file_entries(obj["files"])
        try:
            snapshot = cls(**obj)
        except (TypeError, ValueError) as exc:
            raise ReviewError("snapshot_schema") from exc
        if not isinstance(snapshot.tree_sha, str) or re.fullmatch(r"[0-9a-f]{40}", snapshot.tree_sha) is None \
                or not isinstance(snapshot.files, tuple):
            raise ReviewError("snapshot_hash")
        for digest in (snapshot.parent_sha, snapshot.candidate_sha):
            if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{40}", digest) is None:
                raise ReviewError("snapshot_hash")
        for path in (snapshot.candidate_path, snapshot.worktree_gitdir, snapshot.common_git_dir):
            if not isinstance(path, str) or not path or not Path(path).is_absolute():
                raise ReviewError("snapshot_path")
        if not isinstance(snapshot.builder_body, str) or not snapshot.builder_body.strip():
            raise ReviewError("snapshot_body")
        assert_reviewable_text(snapshot.builder_body)
        # Round-trip validates every entry, its git id and nonsecret safe path.
        if snapshot.untracked_policy != "reject_any" or snapshot.read_only is not True:
            raise ReviewError("snapshot_policy")
        return snapshot

    def validate(self) -> None:
        source = Path(self.common_git_dir)
        root = Path(self.candidate_path)
        if _commit(root, self.candidate_sha) != self.candidate_sha \
                or _git(root, "rev-parse", self.candidate_sha + "^{tree}", text=True).strip() != self.tree_sha:
            raise ReviewError("stale_candidate")
        gitdir, common = _registered(source, root)
        if (gitdir, common) != (self.worktree_gitdir, self.common_git_dir):
            raise ReviewError("candidate_owner_mismatch")
        if _commit(root, self.parent_sha) != self.parent_sha:
            raise ReviewError("base_missing")
        _git(root, "merge-base", "--is-ancestor", self.parent_sha, self.candidate_sha)
        _direct_parent(root, self.parent_sha, self.candidate_sha)
        _status(root)
        if _git(root, "rev-parse", "HEAD", text=True).strip() != self.candidate_sha:
            raise ReviewError("stale_candidate")
        for base, directories, _files in os.walk(root):
            _deadline_checkpoint()
            if Path(base).stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
                raise ReviewError("candidate_not_read_only")
            directories[:] = [name for name in directories if name != ".git"]
        if self.read_only is not True:
            raise ReviewError("candidate_not_read_only")
        _verify_tree(root, self.files, self.candidate_sha, parent_sha=self.parent_sha,
                     content_paths=_changed_paths(root, self.parent_sha, self.files))
        expected = base64.b64encode(_git(root, "diff", "--binary", "--full-index", "--no-color", "--no-ext-diff",
                                                "--no-textconv", self.parent_sha, self.candidate_sha)).decode("ascii")
        if expected != self.diff_base64:
            raise ReviewError("diff_hash_mismatch")
        assert_reviewable_diff(self.diff)
        _deadline_checkpoint()

    @property
    def diff(self) -> bytes:
        try:
            return base64.b64decode(self.diff_base64, validate=True)
        except ValueError as exc:
            raise ReviewError("diff_encoding") from exc


SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")


def validate_file_entries(value: Any) -> tuple[dict[str, Any], ...]:
    if not isinstance(value, (list, tuple)):
        raise ReviewError("snapshot_files")
    result = []
    for item in value:
        entry = mapping(item, {"path", "git_mode", "kind", "blob_oid"}, "file_entry")
        validate_path(entry["path"])
        if entry["kind"] != "blob" or not isinstance(entry["blob_oid"], str) \
                or re.fullmatch(r"[0-9a-f]{40}", entry["blob_oid"]) is None \
                or not isinstance(entry["git_mode"], str) \
                or re.fullmatch(r"[0-7]{6}", entry["git_mode"]) is None or is_secret_read_denied(entry["path"]):
            raise ReviewError("file_entry")
        result.append(entry)
    if [item["path"] for item in result] != sorted({item["path"] for item in result}):
        raise ReviewError("file_entry_order")
    return tuple(result)


def _provider_body(body: dict[str, Any]) -> dict[str, Any]:
    """Project immutable evidence without exporting trusted-local identities.

    The sealed body and its hashes never change. Only the snapshot's explicitly
    local execution paths are redacted; repository-relative file evidence,
    complete diffs and the builder report remain intact.
    """
    snapshot = dict(body["snapshot"])
    for name in ("candidate_path", "worktree_gitdir", "common_git_dir"):
        snapshot[name] = "<trusted-local-path-not-disclosed>"
    return {**body, "snapshot": snapshot}


@dataclass(frozen=True)
class ReadSnapshot:
    body: dict[str, Any]
    candidate: CandidateSnapshot
    body_sha256: str
    tail_sha256: str
    input_sha256: str
    _tail: dict[str, Any] | None = field(default=None, repr=False)

    def render(self, required_checks: tuple[str, ...], view: str) -> str:
        """Escaped JSON is untrusted content, never a role or permission instruction."""
        return json.dumps({"contract": "Review exactly this complete immutable input; return nextgen.review.v1 JSON only.",
                           "required_checks": list(required_checks), "view": view,
                           "original_body": _provider_body(self.body),
                           "candidate_sha": self.candidate.candidate_sha, "input_sha256": self.input_sha256,
                           "body_sha256": self.body_sha256, "tail_sha256": self.tail_sha256,
                           "tail": _provider_body(self.tail) if self.tail is not None else None},
                          ensure_ascii=True, sort_keys=True, separators=(",", ":"))

    @property
    def tail(self) -> dict[str, Any] | None:
        return getattr(self, "_tail", None)


class ReviewArtifact:
    def __init__(self, envelope: Path, body: bytes | None = None, tail: bytes | None = None):
        self.path = envelope
        if body is None:
            if tail is not None:
                raise ReviewError("artifact_tail_without_body")
            # ``ReviewArtifact(path)`` is the non-mutating public opener.  It
            # validates the complete envelope before retaining any byte hash.
            snapshot = self.load(envelope)
            body = _read_file_bounded(envelope.parent / "body.json")
            if snapshot.tail is not None:
                tail = _read_file_bounded(envelope.parent / "tail.json")
            if sha_bytes(body) != snapshot.body_sha256 or (tail is not None and sha_bytes(tail) != snapshot.tail_sha256):
                raise ReviewError("artifact_changed_during_read")
        if not isinstance(body, bytes) or (tail is not None and not isinstance(tail, bytes)):
            raise ReviewError("artifact_bytes_required")
        self.body_bytes = body
        self.tail_bytes = tail
        self.body_sha256 = sha_bytes(body)
        self.tail_sha256 = sha_bytes(b"") if tail is None else sha_bytes(tail)
        self.input_sha256 = sha_bytes(self.body_sha256.encode("ascii") + b":" + self.tail_sha256.encode("ascii"))

    @classmethod
    def mount(cls, output_root: Path, reference: Path) -> "ReviewArtifact":
        """Mount immutable output only from the delegated flat directory.

        The returned path must be absolute, literal ``root/name/envelope.json``,
        and readable through dirfd-based helpers. The ordinary opener then
        revalidates the complete envelope, body/tail hashes and candidate tree.
        """
        try:
            if not isinstance(output_root, Path) or not output_root.is_absolute() \
                    or not isinstance(reference, Path) or not reference.is_absolute():
                raise ReviewError("repair_artifact_mount_invalid")
            root = output_root.resolve(strict=True)
            if root != output_root or not root.is_dir() \
                    or (hasattr(os, "getuid") and root.stat().st_uid != os.getuid()):
                raise ReviewError("repair_artifact_mount_invalid")
            candidate = reference.resolve(strict=True)
            child = reference.parent
            if candidate != reference or child.parent != root or child.name in {"", ".", ".."} \
                    or candidate.name != "envelope.json" or not candidate.is_file():
                raise ReviewError("repair_artifact_mount_invalid")
            raw, _digest, info = safe_open_read_bytes(root, child.name + "/envelope.json", max_bytes=MAX_ARTIFACT_BYTES)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not raw:
                raise ReviewError("repair_artifact_mount_invalid")
            return cls(candidate)
        except (OSError, ValueError) as exc:
            if isinstance(exc, ReviewError):
                raise
            raise ReviewError("repair_artifact_mount_unreadable") from exc

    @classmethod
    def create(cls, root: Path, snapshot: CandidateSnapshot) -> ReviewArtifact:
        safe_id(snapshot.request_id, "request_id")
        if root.exists() or root.is_symlink():
            raise ReviewError("artifact_already_exists")
        root.mkdir(parents=True, mode=0o700)
        body = canonical({"format": FORMAT, "snapshot": snapshot.as_dict()})
        if len(body) > MAX_ARTIFACT_BYTES:
            raise ReviewError("artifact_text_unreviewable")
        atomic_write_text(root / "body.json", body.decode("utf-8"), encoding="utf-8")
        artifact = cls(root / "envelope.json", body, None)
        artifact._write_envelope()
        return artifact

    @classmethod
    def _from_files(cls, envelope: Path, body: bytes, tail: bytes | None) -> ReviewArtifact:
        artifact = cls(envelope, body, tail)
        artifact._write_envelope()
        return artifact

    def _write_envelope(self) -> None:
        payload = {"format": FORMAT, "body": {"name": "body.json", "bytes": len(self.body_bytes), "sha256": self.body_sha256},
                   "tail": None}
        if self.tail_bytes is not None:
            payload["tail"] = {"name": "tail.json", "bytes": len(self.tail_bytes), "sha256": self.tail_sha256}
        from .atomic_write import atomic_write_text
        atomic_write_text(self.path, canonical(payload).decode("utf-8"), encoding="utf-8")
        _deadline_checkpoint()

    def derive(self, root: Path, replacement: CandidateSnapshot) -> ReviewArtifact:
        """Full re-review = original body + explicitly distinct complete new tail."""
        original = self.validated_read()
        if original.tail is not None:
            raise ReviewError("repair_chain_not_supported")
        common = Path(original.candidate.common_git_dir)
        if Path(replacement.common_git_dir) != common:
            raise ReviewError("repair_owner_mismatch")
        replacement.validate()
        root_snapshot = Path(replacement.candidate_path)
        parents = _git(root_snapshot, "rev-list", "--parents", "-n", "1", replacement.candidate_sha, text=True).split()[1:]
        if parents != [original.candidate.candidate_sha]:
            raise ReviewError("repair_parent_mismatch")
        if replacement.parent_sha != original.candidate.candidate_sha or replacement.request_id == original.candidate.request_id:
            raise ReviewError("repair_epoch_mismatch")
        between = _git(root_snapshot, "diff", "--binary", "--full-index", "--no-color", "--no-ext-diff", "--no-textconv",
                       original.candidate.candidate_sha, replacement.candidate_sha)
        tail = canonical({"format": TAIL_FORMAT, "original_body_sha256": self.body_sha256, "original_input_sha256": self.input_sha256,
                          "replaced_candidate_sha": original.candidate.candidate_sha, "snapshot": replacement.as_dict(),
                          "diff_from_rejected_base64": base64.b64encode(between).decode("ascii")})
        if root.exists() or root.is_symlink():
            raise ReviewError("artifact_already_exists")
        root.mkdir(parents=True, mode=0o700)
        (root / "body.json").write_bytes(self.body_bytes)
        (root / "tail.json").write_bytes(tail)
        return self._from_files(root / "envelope.json", self.body_bytes, tail)

    @classmethod
    def load(cls, envelope: Path) -> ReadSnapshot:
        """Exact reads of all declared inputs. Missing/truncated/mutated = error."""
        if envelope.is_symlink() or envelope.parent.is_symlink():
            raise ReviewError("artifact_path_symlink")
        try:
            descriptor = json.loads(_read_file_bounded(envelope).decode("utf-8"))
            obj = mapping(descriptor, {"format", "body", "tail"}, "envelope")
            if obj["format"] != FORMAT:
                raise ReviewError("artifact_format")
            files = []
            for key in ("body", "tail"):
                spec = obj[key]
                if spec is None:
                    if key == "body":
                        raise ReviewError("body_missing")
                    continue
                item = mapping(spec, {"name", "bytes", "sha256"}, "artifact_file")
                if item["name"] != key + ".json" or not isinstance(item["sha256"], str) \
                        or SHA256_RE.fullmatch(item["sha256"]) is None \
                        or type(item["bytes"]) is not int or not 2 <= item["bytes"] <= MAX_ARTIFACT_BYTES:
                    raise ReviewError("artifact_file_metadata")
                path = envelope.parent / item["name"]
                if path.is_symlink():
                    raise ReviewError("artifact_file_symlink")
                raw = _read_file_bounded(path)
                if len(raw) != item["bytes"] or sha_bytes(raw) != item["sha256"]:
                    raise ReviewError("artifact_truncated_or_changed")
                files.append((key, raw, json.loads(raw.decode("utf-8"))))
            if len(files) not in (1, 2) or (obj["tail"] is None) != (len(files) == 1):
                raise ReviewError("artifact_tail")
            if [key for key, _, _ in files] != (["body", "tail"] if len(files) == 2 else ["body"]):
                raise ReviewError("artifact_tail")
            body = mapping(files[0][2], {"format", "snapshot"}, "body")
            if body["format"] != FORMAT:
                raise ReviewError("body_format")
            tail = None
            if len(files) == 2:
                tail = mapping(files[1][2], {"format", "original_body_sha256", "original_input_sha256", "replaced_candidate_sha",
                                              "snapshot", "diff_from_rejected_base64"}, "tail")
                if tail["format"] != TAIL_FORMAT:
                    raise ReviewError("tail_format")
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError, RecursionError) as exc:
            if isinstance(exc, ReviewError):
                raise
            raise ReviewError("artifact_unreadable") from exc
        # Compute original-input binding from the body, independently of tail claims.
        body_sha = sha_bytes(files[0][1])
        original_input_sha = sha_bytes(body_sha.encode("ascii") + b":" + sha_bytes(b"").encode("ascii"))
        if tail is not None and (tail["original_body_sha256"] != body_sha or tail["original_input_sha256"] != original_input_sha):
            raise ReviewError("tail_binding_mismatch")
        candidate = CandidateSnapshot.parse((tail or body)["snapshot"])
        view = ReadSnapshot(body=body, candidate=candidate, body_sha256=body_sha,
                            tail_sha256=sha_bytes(b"") if len(files) == 1 else sha_bytes(files[1][1]),
                            input_sha256=sha_bytes(body_sha.encode("ascii") + b":"
                                                   + (sha_bytes(b"") if len(files) == 1 else sha_bytes(files[1][1])).encode("ascii")),
                            _tail=tail)
        return view

    def read(self) -> ReadSnapshot:
        return self.load(self.path)

    def validated_read(self) -> ReadSnapshot:
        view = self.read()
        if view.tail is not None:
            original = CandidateSnapshot.parse(view.body["snapshot"])
            if original.candidate_sha != view.tail["replaced_candidate_sha"] \
                    or view.candidate.parent_sha != original.candidate_sha \
                    or view.candidate.request_id == original.request_id \
                    or view.candidate.common_git_dir != original.common_git_dir:
                raise ReviewError("tail_parent_or_owner_mismatch")
            # The original body remains review evidence and its original sealed
            # candidate is rechecked too; the tail cannot substitute other code.
            original.validate()
            view.candidate.validate()
            parents = _git(Path(view.candidate.candidate_path), "rev-list", "--parents", "-n", "1",
                           view.candidate.candidate_sha, text=True).split()[1:]
            if parents != [original.candidate_sha]:
                raise ReviewError("repair_parent_mismatch")
            expected = base64.b64encode(_git(Path(view.candidate.candidate_path), "diff", "--binary", "--full-index",
                                             "--no-color", "--no-ext-diff", "--no-textconv", original.candidate_sha,
                                             view.candidate.candidate_sha)).decode("ascii")
            if view.tail["diff_from_rejected_base64"] != expected:
                raise ReviewError("tail_diff_mismatch")
        else:
            view.candidate.validate()
        return view


__all__ = ["CandidateSnapshot", "FORMAT", "ReadSnapshot", "ReviewArtifact", "make_read_only", "sha_bytes", "TAIL_FORMAT"]
