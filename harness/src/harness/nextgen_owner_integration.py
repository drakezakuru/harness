"""Explicit owner application of one already validated detached candidate.

The review and outbox remain immutable historical evidence.  This module adds
only an operator-invoked fast-forward and a separate, deterministic outcome
receipt.  It neither reads live acknowledgements nor constructs provider/model
objects.  ``--apply`` is an explicit trusted-local CLI gesture, not
cryptographic authentication and never authority derived from artifact text.
"""
from __future__ import annotations

import base64
import fcntl
import hashlib
import os
import re
import stat
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterator

from .atomic_write import ToolError, atomic_write_bytes, safe_open_read_bytes
from .nextgen_policy import PinnedStateDirectory, prebind_root, safe_rooted_path
from .nextgen_program_store import read_composition_file
from .nextgen_provider_inspection import (
    _combined_processes,
    _read_main_state,
    _read_records,
    _typed_records,
    _usage,
    _validate_execution_result,
    _verified_candidate,
)
from .nextgen_provider_runtime import ProviderComposition, read_private_json
from .nextgen_review_artifact import ReviewArtifact, _commit, _direct_parent, _git, _tree
from .nextgen_review_models import canonical
from .nextgen_work import WorkError, digest_json

OUTCOME_FORMAT = "nextgen.owner-integration-outcome.v1"
REPORT_FORMAT = "nextgen.owner-integration-report.v1"
_OUTCOME_DIRECTORY = "owner-integration"
_SAFE_CODE = re.compile(r"[a-z0-9_.:-]{1,160}\Z").fullmatch


class OwnerIntegrationError(WorkError):
    """Stable typed refusal; repository bodies and raw Git errors stay private."""


def _code(exc: BaseException, fallback: str = "owner:integration_failed") -> str:
    value = str(exc)
    return value if _SAFE_CODE(value) else fallback


@contextmanager
def _admission(state: Path) -> Iterator[None]:
    """Serialize cooperating writers through the already pinned private root."""
    root = PinnedStateDirectory(state, readonly=True)
    locked = False
    try:
        try:
            fcntl.flock(root._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError as exc:
            raise OwnerIntegrationError("owner:integration_busy") from exc
        yield
    finally:
        if locked:
            fcntl.flock(root._fd, fcntl.LOCK_UN)
        root.close()


def _private_ancestry(path: Path) -> None:
    """Reject shared-writable source ancestry and non-owned repository roots."""
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise OwnerIntegrationError("owner:destination_not_canonical")
    for current in (path, *path.parents):
        info = current.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) \
                or info.st_uid not in {0, os.getuid()}:
            raise OwnerIntegrationError("owner:destination_owner_or_type")
        shared = bool(stat.S_IMODE(info.st_mode) & 0o022)
        if shared and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX):
            raise OwnerIntegrationError("owner:destination_shared_directory")
    if path.stat().st_uid != os.getuid():
        raise OwnerIntegrationError("owner:destination_owner_or_type")


def _repository_state(root: Path) -> dict[str, Any]:
    head = _commit(root, "HEAD")
    branch = _git(root, "symbolic-ref", "--quiet", "--short", "HEAD", text=True).strip()
    tree = _git(root, "rev-parse", "HEAD^{tree}", text=True).strip()
    status = _git(root, "status", "--porcelain=v1", "--untracked-files=all",
                  "--ignored=matching", text=True)
    return {"head_sha": head, "tree_sha": tree, "branch": branch,
            "status_clean": status == ""}


def _common_git_directory(root: Path) -> Path:
    value = _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir",
                 text=True).strip()
    path = Path(value)
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise OwnerIntegrationError("owner:candidate_owner_mismatch")
    return path


def _changed_paths(base_entries: tuple[dict[str, Any], ...],
                   candidate_entries: tuple[dict[str, Any], ...]) -> set[str]:
    def identities(entries):
        return {item["path"]: (item["blob_oid"], item["git_mode"], item["kind"])
                for item in entries}
    base, candidate = identities(base_entries), identities(candidate_entries)
    return {path for path in set(base) | set(candidate)
            if base.get(path) != candidate.get(path)}


def _outbox_evidence(delivery: Any) -> dict[str, Any]:
    return {
        "delivery_id": delivery.delivery_id,
        "payload_digest": delivery.payload_digest,
        "status": delivery.status,
        "historical_integration": delivery.payload["integration"],
        "historical_disposition": "detached-reviewed-not-integrated",
        "mutated_by_owner_integration": False,
    }


@dataclass
class _Prepared:
    composition: ProviderComposition
    binding: Any
    current: dict[str, Any]
    execution: Any
    review: Any
    artifact: Any
    artifact_bytes: bytes
    initial: dict[str, Any]
    target_entry: dict[str, Any]
    target_bytes: bytes
    receipt_path: Path
    saved_receipt: dict[str, Any] | None

    @property
    def candidate(self):
        return self.execution.candidate

    @property
    def snapshot(self):
        return self.artifact.candidate


def _read_saved_receipt(state: Path, candidate_sha: str) -> tuple[Path, dict[str, Any] | None]:
    directory = state / _OUTCOME_DIRECTORY
    path = directory / (candidate_sha + ".json")
    if directory.is_symlink():
        raise OwnerIntegrationError("owner:receipt_path")
    if directory.exists():
        info = directory.stat()
        if not directory.is_dir() or info.st_uid != os.getuid() \
                or stat.S_IMODE(info.st_mode) != 0o700:
            raise OwnerIntegrationError("owner:receipt_private_directory_required")
    if path.is_symlink():
        raise OwnerIntegrationError("owner:receipt_path")
    if not path.exists():
        return path, None
    try:
        value, _raw, _path = read_private_json(path)
    except (OSError, ValueError, TypeError, WorkError) as exc:
        raise OwnerIntegrationError("owner:receipt_invalid") from exc
    return path, value


def _load_reviewed(composition: ProviderComposition, binding: Any, state: Path):
    current = _read_main_state(state, composition, binding)
    records = _read_records(state, current["attempt"])
    execution, review, nonpass, reservations, _observations, process_evidence = _typed_records(
        records, current["task"])
    if execution is None or review is None or nonpass is not None:
        raise OwnerIntegrationError("owner:accepted_review_required")
    processes = _combined_processes(execution, process_evidence)
    root = state / "composition"
    receipts, accepted_review, _sources = _usage(
        root, current["attempt"], execution.candidate, review, nonpass,
        execution, processes, composition,
    )
    if not _verified_candidate(
            current, execution, review, accepted_review, receipts, current["outbox"],
            composition, root, processes, reservations):
        raise OwnerIntegrationError("owner:accepted_review_required")
    _validate_execution_result(execution, root, composition)
    delivery = current["outbox"]
    attempt = current["attempt"]
    if attempt is None or delivery.delivery_id != "generation:" + attempt.attempt_id \
            or delivery.payload_digest != digest_json(delivery.payload) \
            or delivery.payload.get("candidate_ref") != execution.candidate.to_dict():
        raise OwnerIntegrationError("owner:outbox_lineage")
    artifact_path = Path(execution.candidate.artifact_path)
    try:
        relative = artifact_path.relative_to(root)
    except ValueError as exc:
        raise OwnerIntegrationError("owner:artifact_scope") from exc
    artifact_bytes, _digest, _info = read_composition_file(root, relative)
    if hashlib.sha256(artifact_bytes.rstrip(b"\n")).hexdigest() != execution.candidate.artifact_sha256:
        raise OwnerIntegrationError("owner:artifact_binding")
    return current, execution, review, artifact_bytes


def _prepare(composition: ProviderComposition, state: Path, destination: str,
             declared_branch: str) -> _Prepared:
    if destination in {"main", "master"} or declared_branch in {"main", "master", ""}:
        raise OwnerIntegrationError("owner:default_branch_forbidden")
    selected = Path(destination)
    if not destination or not selected.is_absolute() \
            or str(selected) != composition.source_repository:
        raise OwnerIntegrationError("owner:destination_mismatch")
    _private_ancestry(selected)
    if declared_branch != composition.branch:
        raise OwnerIntegrationError("owner:destination_branch_mismatch")
    current_binding = prebind_root(selected, program_id=composition.program_id,
                                   branch=declared_branch)
    if current_binding.fixture:
        raise OwnerIntegrationError("owner:fixture_destination_forbidden")
    current_binding.verify()
    # The marker/root/branch/device/inode come from the current trusted Git
    # inspection.  The base remains the original composition lineage even on
    # an exact post-apply replay, when HEAD is the candidate rather than base.
    binding = replace(current_binding, base_sha=composition.base_sha)
    current, execution, review, artifact_bytes = _load_reviewed(
        composition, binding, state)
    candidate = execution.candidate
    artifact = ReviewArtifact(Path(candidate.artifact_path)).validated_read()
    snapshot = artifact.candidate
    if snapshot.candidate_sha != candidate.candidate_sha \
            or snapshot.parent_sha != candidate.parent_base_sha \
            or candidate.parent_base_sha != composition.base_sha \
            or (artifact.body_sha256, artifact.tail_sha256, artifact.input_sha256) != (
                candidate.body_sha256, candidate.tail_sha256, candidate.input_sha256):
        raise OwnerIntegrationError("owner:candidate_lineage")
    if _common_git_directory(selected) != Path(snapshot.common_git_dir).resolve(strict=True):
        raise OwnerIntegrationError("owner:candidate_owner_mismatch")
    if _commit(selected, candidate.parent_base_sha) != candidate.parent_base_sha \
            or _commit(selected, candidate.candidate_sha) != candidate.candidate_sha:
        raise OwnerIntegrationError("owner:candidate_unavailable")
    _direct_parent(selected, candidate.parent_base_sha, candidate.candidate_sha)
    if _git(selected, "rev-list", "--count", candidate.parent_base_sha + ".." +
            candidate.candidate_sha, text=True).strip() != "1":
        raise OwnerIntegrationError("owner:candidate_not_single_commit")
    base_tree = _git(selected, "rev-parse", candidate.parent_base_sha + "^{tree}",
                     text=True).strip()
    candidate_tree = _git(selected, "rev-parse", candidate.candidate_sha + "^{tree}",
                          text=True).strip()
    if base_tree != composition.base_tree or candidate_tree != snapshot.tree_sha:
        raise OwnerIntegrationError("owner:candidate_tree_mismatch")
    changed = _changed_paths(_tree(selected, candidate.parent_base_sha), snapshot.files)
    if changed != {composition.target}:
        raise OwnerIntegrationError("owner:candidate_scope")
    expected_diff = base64.b64encode(_git(
        selected, "diff", "--binary", "--full-index", "--no-color", "--no-ext-diff",
        "--no-textconv", candidate.parent_base_sha, candidate.candidate_sha,
    )).decode("ascii")
    if expected_diff != snapshot.diff_base64:
        raise OwnerIntegrationError("owner:candidate_diff_mismatch")
    matches = [item for item in snapshot.files if item["path"] == composition.target]
    if len(matches) != 1 or matches[0]["git_mode"] not in {"100644", "100755"}:
        raise OwnerIntegrationError("owner:target_not_regular")
    entry = matches[0]
    target_bytes = _git(selected, "cat-file", "blob", entry["blob_oid"])
    git_blob = hashlib.sha1(("blob " + str(len(target_bytes)) + "\0").encode("ascii") +
                            target_bytes).hexdigest()
    if git_blob != entry["blob_oid"] or target_bytes != composition.content.encode("utf-8"):
        raise OwnerIntegrationError("owner:target_content_mismatch")
    receipt_path, saved_receipt = _read_saved_receipt(state, candidate.candidate_sha)
    initial = _repository_state(selected)
    if initial["branch"] != declared_branch or not initial["status_clean"]:
        raise OwnerIntegrationError("owner:source_branch_or_dirty")
    if initial["head_sha"] == candidate.parent_base_sha and initial["tree_sha"] != composition.base_tree:
        raise OwnerIntegrationError("owner:source_tree_mismatch")
    if initial["head_sha"] not in {candidate.parent_base_sha, candidate.candidate_sha}:
        raise OwnerIntegrationError("owner:source_base_mismatch")
    if initial["head_sha"] == candidate.candidate_sha and initial["tree_sha"] != snapshot.tree_sha:
        raise OwnerIntegrationError("owner:source_tree_mismatch")
    return _Prepared(composition, binding, current, execution, review, artifact,
                     artifact_bytes, initial, entry, target_bytes, receipt_path,
                     saved_receipt)


def _assert_premerge(prepared: _Prepared) -> None:
    prepared.binding.verify()
    current = _repository_state(prepared.binding.path)
    if current != prepared.initial or current["head_sha"] != prepared.candidate.parent_base_sha:
        raise OwnerIntegrationError("owner:source_changed_before_apply")
    if _common_git_directory(prepared.binding.path) != Path(
            prepared.snapshot.common_git_dir).resolve(strict=True):
        raise OwnerIntegrationError("owner:candidate_owner_mismatch")
    _direct_parent(prepared.binding.path, prepared.candidate.parent_base_sha,
                   prepared.candidate.candidate_sha)
    # Revalidate the detached bytes, owner and complete diff immediately before
    # the only Git mutation.  No artifact-provided executable/URI is inherited.
    ReviewArtifact(Path(prepared.candidate.artifact_path)).validated_read()


def _verify_applied(prepared: _Prepared) -> dict[str, Any]:
    prepared.binding.verify()
    current = _repository_state(prepared.binding.path)
    if current != {"head_sha": prepared.candidate.candidate_sha,
                   "tree_sha": prepared.snapshot.tree_sha,
                   "branch": prepared.composition.branch, "status_clean": True}:
        raise OwnerIntegrationError("owner:post_apply_identity")
    _direct_parent(prepared.binding.path, prepared.candidate.parent_base_sha,
                   prepared.candidate.candidate_sha)
    path = safe_rooted_path(prepared.binding, prepared.composition.target,
                            allow_missing=False, must_exist=True)
    raw, _digest, info = safe_open_read_bytes(
        prepared.binding.path, prepared.composition.target, max_bytes=1024)
    if path != prepared.binding.path / prepared.composition.target \
            or raw != prepared.target_bytes or info.st_uid != os.getuid() \
            or info.st_nlink != 1 or info.st_mode & 0o022 \
            or bool(info.st_mode & 0o111) != (prepared.target_entry["git_mode"] == "100755"):
        raise OwnerIntegrationError("owner:post_apply_target")
    artifact_relative = Path(prepared.candidate.artifact_path).relative_to(
        prepared.receipt_path.parent.parent / "composition")
    artifact_bytes, _digest, _info = read_composition_file(
        prepared.receipt_path.parent.parent / "composition", artifact_relative)
    if artifact_bytes != prepared.artifact_bytes:
        raise OwnerIntegrationError("owner:artifact_changed")
    current_state = _read_main_state(
        prepared.receipt_path.parent.parent, prepared.composition, prepared.binding)
    if current_state["outbox"] != prepared.current["outbox"] \
            or current_state["task"] != prepared.current["task"]:
        raise OwnerIntegrationError("owner:historical_state_changed")
    ReviewArtifact(Path(prepared.candidate.artifact_path)).validated_read()
    return current


def _probe_after(root: Path) -> dict[str, Any]:
    try:
        current = _repository_state(root)
        return {"head_sha": current["head_sha"], "tree_sha": current["tree_sha"],
                "branch": current["branch"], "status_clean": current["status_clean"]}
    except (OSError, ValueError, TypeError, WorkError, ToolError) as exc:
        return {"head_sha": "", "tree_sha": "", "branch": "",
                "status_clean": False, "probe_error": _code(exc, "owner:post_apply_probe")}


def _outcome(prepared: _Prepared, after: dict[str, Any], *, status: str,
             verified: bool, error: str = "") -> dict[str, Any]:
    candidate = prepared.candidate
    return {
        "format": OUTCOME_FORMAT,
        "status": status,
        "operator_gesture": "integrate-once --apply",
        "authority_scope": "one-owner-selected-reviewed-candidate",
        "model_verified": False,
        "provider_calls": 0,
        "provider_live_ack": "not-read-not-used",
        "destination_repository": prepared.composition.source_repository,
        "destination_branch": prepared.composition.branch,
        "config_digest": prepared.composition.config_digest,
        "candidate_ref": candidate.to_dict(),
        "candidate_tree_sha": prepared.snapshot.tree_sha,
        "candidate_diff_sha256": hashlib.sha256(prepared.snapshot.diff).hexdigest(),
        "review": {
            "verdict": prepared.review.verdict,
            "result_sha256": prepared.review.result_sha256,
            "artifact_sha256": prepared.review.artifact_sha256,
            "input_sha256": candidate.input_sha256,
            "technical_session_id": prepared.review.technical_session_id,
            "client_session_id": prepared.review.client_session_id,
        },
        "outbox": _outbox_evidence(prepared.current["outbox"]),
        # Replay starts at the candidate HEAD, but an outcome always records
        # the original validated integration boundary, never replay as a new FF.
        "before": {"head_sha": candidate.parent_base_sha,
                   "tree_sha": prepared.composition.base_tree,
                   "branch": prepared.composition.branch, "status_clean": True},
        "after": after,
        "target": {
            "path": prepared.composition.target,
            "git_mode": prepared.target_entry["git_mode"],
            "blob_oid": prepared.target_entry["blob_oid"],
            "sha256": hashlib.sha256(prepared.target_bytes).hexdigest(),
            "bytes": len(prepared.target_bytes),
        },
        "changed_paths": [prepared.composition.target],
        "commit_delta": 1,
        "git_and_target_identity_verified": verified,
        "verification_error": error,
    }


def _persist(prepared: _Prepared, receipt: dict[str, Any]) -> tuple[str, str]:
    state = prepared.receipt_path.parent.parent
    directory = prepared.receipt_path.parent
    if directory.is_symlink():
        raise OwnerIntegrationError("owner:receipt_path")
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
    except OSError as exc:
        raise OwnerIntegrationError("owner:receipt_write_failed") from exc
    info = directory.stat()
    if not directory.is_dir() or info.st_uid != os.getuid() \
            or stat.S_IMODE(info.st_mode) != 0o700:
        raise OwnerIntegrationError("owner:receipt_private_directory_required")
    raw = canonical(receipt)
    if len(raw) > 65536:
        raise OwnerIntegrationError("owner:receipt_bounds")
    try:
        atomic_write_bytes(prepared.receipt_path, raw, workspace=state,
                           mode=0o600, expect_missing=True)
        saved, saved_raw, _path = read_private_json(prepared.receipt_path)
    except (OSError, ValueError, TypeError, WorkError, ToolError) as exc:
        raise OwnerIntegrationError("owner:receipt_write_failed") from exc
    if saved != receipt or saved_raw != raw:
        raise OwnerIntegrationError("owner:receipt_readback_mismatch")
    return str(prepared.receipt_path), hashlib.sha256(raw).hexdigest()


def _receipt_view(receipt: dict[str, Any], persisted: tuple[str, str] | None,
                  error: str = "") -> dict[str, Any]:
    return {"receipt": receipt, "receipt_path": None if persisted is None else persisted[0],
            "receipt_sha256": None if persisted is None else persisted[1],
            "receipt_error": error}


def _report(prepared: _Prepared, decision: str, *, integrated: bool,
            requires_owner_apply: bool, receipt_view: dict[str, Any] | None = None) -> dict[str, Any]:
    view = receipt_view or _receipt_view(None, None)
    candidate = prepared.candidate
    source = prepared.initial
    at_parent = source["head_sha"] == candidate.parent_base_sha
    return {
        "command": "integrate-once",
        "format": REPORT_FORMAT,
        "decision": decision,
        "integrated": integrated,
        "requires_owner_apply": requires_owner_apply,
        "owner_gesture": "explicit-operator-cli-apply",
        "owner_identity_cryptographically_verified": False,
        "provider_calls": 0,
        "model_verified": False,
        "candidate_sha": candidate.candidate_sha,
        "candidate_tree_sha": prepared.snapshot.tree_sha,
        "candidate_ref": candidate.to_dict(),
        "candidate_diff_sha256": hashlib.sha256(prepared.snapshot.diff).hexdigest(),
        "generation_id": candidate.generation_id,
        "config_digest": prepared.composition.config_digest,
        "source": dict(source),
        "destination": {
            "repository": prepared.composition.source_repository,
            "branch": prepared.composition.branch,
        },
        # Reaching this view means _prepare already proved these exact gates.
        # Eligibility describes the admission snapshot, never a new merge grant.
        "fast_forward": {
            "eligible": at_parent,
            "evaluated_at": "admission",
            "basis": "source-head-matches-reviewed-parent" if at_parent
            else "source-head-matches-reviewed-candidate",
            "direct_parent_verified": True,
            "single_commit_verified": True,
            "base_tree_verified": True,
            "candidate_tree_verified": True,
            "changed_paths": [prepared.composition.target],
        },
        "review": {
            "verdict": prepared.review.verdict,
            "result_sha256": prepared.review.result_sha256,
            "artifact_sha256": prepared.review.artifact_sha256,
            "input_sha256": candidate.input_sha256,
            "body_sha256": candidate.body_sha256,
            "tail_sha256": candidate.tail_sha256,
            "roles": [
                {"role": "technical", "session_id": prepared.review.technical_session_id},
                {"role": "client", "session_id": prepared.review.client_session_id},
            ],
        },
        "target": {
            "path": prepared.composition.target,
            "git_mode": prepared.target_entry["git_mode"],
            "blob_oid": prepared.target_entry["blob_oid"],
            "sha256": hashlib.sha256(prepared.target_bytes).hexdigest(),
            "bytes": len(prepared.target_bytes),
        },
        "outbox": _outbox_evidence(prepared.current["outbox"]),
        **view,
    }


def _unconfirmed(prepared: _Prepared, error: str) -> dict[str, Any]:
    after = _probe_after(prepared.binding.path)
    receipt = _outcome(prepared, after, status="applied_receipt_unconfirmed",
                       verified=False, error=error)
    persisted = None
    receipt_error = ""
    try:
        persisted = _persist(prepared, receipt)
    except (OSError, ValueError, TypeError, WorkError, ToolError) as exc:
        receipt_error = _code(exc, "owner:receipt_write_failed")
    return _report(prepared, "applied_receipt_unconfirmed", integrated=False,
                   requires_owner_apply=False,
                   receipt_view=_receipt_view(receipt, persisted, receipt_error))


def _apply(prepared: _Prepared) -> dict[str, Any]:
    if prepared.saved_receipt is not None:
        raise OwnerIntegrationError("owner:receipt_unexpected_before_apply")
    _assert_premerge(prepared)
    try:
        _git(prepared.binding.path, "merge", "--ff-only", "--no-edit",
             prepared.candidate.candidate_sha)
    except (OSError, ValueError, TypeError, WorkError, ToolError) as exc:
        after = _probe_after(prepared.binding.path)
        unchanged = after.get("head_sha") == prepared.candidate.parent_base_sha \
            and after.get("tree_sha") == prepared.composition.base_tree \
            and after.get("branch") == prepared.composition.branch \
            and after.get("status_clean") is True
        if unchanged:
            raise OwnerIntegrationError("owner:git_merge_failed") from exc
        return _unconfirmed(prepared, _code(exc, "owner:git_merge_failed"))
    try:
        after = _verify_applied(prepared)
        receipt = _outcome(prepared, after, status="owner-applied", verified=True)
        persisted = _persist(prepared, receipt)
        return _report(prepared, "owner-applied", integrated=True,
                       requires_owner_apply=False,
                       receipt_view=_receipt_view(receipt, persisted))
    except (OSError, ValueError, TypeError, WorkError, ToolError) as exc:
        return _unconfirmed(prepared, _code(exc))


def _replay(prepared: _Prepared) -> dict[str, Any]:
    if prepared.saved_receipt is None:
        raise OwnerIntegrationError("owner:integration_unconfirmed_receipt_missing")
    after = _verify_applied(prepared)
    expected = _outcome(prepared, after, status="owner-applied", verified=True)
    if prepared.saved_receipt != expected:
        raise OwnerIntegrationError("owner:receipt_mismatch")
    raw = canonical(expected)
    return _report(prepared, "already-owner-applied", integrated=True,
                   requires_owner_apply=False,
                   receipt_view=_receipt_view(
                       expected, (str(prepared.receipt_path), hashlib.sha256(raw).hexdigest())))


def integrate_once(composition: ProviderComposition, state: Path, *, destination: str,
                   branch: str, apply: bool) -> dict[str, Any]:
    """Inspect or explicitly apply one exact reviewed candidate, never a live ACK."""
    if type(composition) is not ProviderComposition or not isinstance(state, Path) \
            or not isinstance(destination, str) or not isinstance(branch, str) \
            or type(apply) is not bool:
        raise OwnerIntegrationError("owner:arguments")
    with _admission(state):
        prepared = _prepare(composition, state, destination, branch)
        if prepared.initial["head_sha"] == prepared.candidate.candidate_sha:
            return _replay(prepared)
        if not apply:
            if prepared.saved_receipt is not None:
                raise OwnerIntegrationError("owner:receipt_unexpected_before_apply")
            return _report(prepared, "requires_owner_apply", integrated=False,
                           requires_owner_apply=True)
        return _apply(prepared)


__all__ = ["OUTCOME_FORMAT", "REPORT_FORMAT", "OwnerIntegrationError", "integrate_once"]
