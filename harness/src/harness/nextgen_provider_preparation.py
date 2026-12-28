"""Assemble one literal or explicitly targeted offline input or live owner-ACK proposal.

The optional offline fixture root is a newly created, private, one-commit Git worktree.
Live preparation instead requires an existing private prebound source whose sole
delta from its explicit upstream parent is ``.nextgen-prebound-root.json``. Neither
path resolves credentials, selects a profile, calls a model, creates an ACK, or
grants live admission.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from .atomic_write import ToolError, atomic_write_bytes
from .nextgen_policy import (
    NextGenPolicy, _protected, _REVIEW_BRANCH, prebind_root, safe_rooted_path,
)
from .nextgen_provider_adapter import provider_grant, provider_intent
from .nextgen_provider_runtime import (
    ACK_FORMAT, CONFIG_FORMAT, ProviderComposition, ProviderConfigError, ProviderRoute,
    ProviderTargetEdit, TARGET_EDIT_FORMAT, _check_secret_reference, read_private_json,
)
from .nextgen_review_models import canonical
from .nextgen_work import SCHEMA_VERSION, WorkError

PREPARATION_FORMAT = "nextgen.provider-preparation.v1"
LIVE_PROPOSAL_FORMAT = "nextgen.provider-live-proposal.v1"
DECISION_REF = "offline:loopback-mock:pass"
MARKER = ".nextgen-prebound-root.json"
SEED = "harness/tests/README"
SEED_BYTES = b"NextGen provider preparation fixture seed\n"
MANAGED_OUTPUTS = frozenset({"composition.json", "harness.toml", "prepare-report.json"})
_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z").fullmatch
_ACK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z").fullmatch
_SHA_RE = re.compile(r"[0-9a-f]{40}\Z").fullmatch
_NUMBER = re.compile(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?\Z").fullmatch
_REJECTED_OPTIONS = (
    "live_ack", "decision_ref", "fallback_url", "fallback_model", "fallback_key_file",
    "retry_max", "max_tokens", "model_profile", "global_profile", "goal", "config_extra",
    "secret_config",
)
_LIVE_ONLY_OPTIONS = (
    "upstream_base_sha", "upstream_base_tree", "proposal_ack_id", "proposal_ack_path",
)
_FLAGS = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | _FLAGS


def _current_uid() -> int:
    return os.getuid()


def _path(value: Any, label: str) -> Path:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ProviderConfigError("provider:prepare_" + label)
    path = Path(value)
    try:
        if not path.is_absolute() or value != str(path) or path.resolve(strict=False) != path:
            raise ProviderConfigError("provider:prepare_" + label)
    except (OSError, ValueError) as exc:
        raise ProviderConfigError("provider:prepare_" + label) from exc
    return path


def _number(value: Any, label: str) -> float:
    if type(value) in (int, float) and not isinstance(value, bool):
        result = float(value)
    elif isinstance(value, str) and len(value) <= 40 and _NUMBER(value):
        try:
            result = float(value)
        except ValueError as exc:
            raise ProviderConfigError("provider:" + label) from exc
    else:
        raise ProviderConfigError("provider:" + label)
    if not math.isfinite(result):
        raise ProviderConfigError("provider:" + label)
    # ProviderRoute and ProviderComposition repeat the authoritative bounds.
    return result


def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or _IDENTIFIER_RE(value) is None:
        raise ProviderConfigError("provider:prepare_" + label)
    return value


def _related(left: Path, right: Path) -> bool:
    return left == right or left in right.parents or right in left.parents


def _directory_info(info: os.stat_result, *, final: bool, private: bool,
                    owned_final: bool = True) -> None:
    if not stat.S_ISDIR(info.st_mode) or info.st_uid not in {0, _current_uid()}:
        raise ProviderConfigError("provider:prepare_directory_owner")
    mode = stat.S_IMODE(info.st_mode)
    shared = bool(mode & 0o022) and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX)
    if shared or final and owned_final and info.st_uid != _current_uid() \
            or final and private and mode != 0o700:
        raise ProviderConfigError("provider:prepare_private_directory")


def _open_chain(path: Path, *, owned_final: bool = True) -> tuple[int, os.stat_result]:
    """Open every path component without following symlinks; pin the final directory."""
    descriptor = -1
    try:
        descriptor = os.open("/", _DIR_FLAGS)
        parts = path.parts[1:]
        if not parts:
            raise ProviderConfigError("provider:prepare_directory_root")
        for index, part in enumerate(parts):
            following = os.open(part, _DIR_FLAGS, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = following
            info = os.fstat(descriptor)
            _directory_info(info, final=index == len(parts) - 1, private=False,
                            owned_final=owned_final)
        return descriptor, os.fstat(descriptor)
    except ProviderConfigError:
        if descriptor >= 0:
            os.close(descriptor)
        raise
    except OSError as exc:
        if descriptor >= 0:
            os.close(descriptor)
        raise ProviderConfigError("provider:prepare_directory_unavailable") from exc


def _open_output(path: Path, *, create: bool, expected: tuple[int, int] | None) -> int:
    parent = -1
    descriptor = -1
    try:
        parent, _info = _open_chain(path.parent, owned_final=False)
        try:
            descriptor = os.open(path.name, _DIR_FLAGS, dir_fd=parent)
        except FileNotFoundError:
            if not create or expected is not None:
                raise ProviderConfigError("provider:prepare_output_missing") from None
            os.mkdir(path.name, 0o700, dir_fd=parent)
            descriptor = os.open(path.name, _DIR_FLAGS, dir_fd=parent)
        info = os.fstat(descriptor)
        _directory_info(info, final=True, private=True)
        if expected is not None and expected != (info.st_dev, info.st_ino):
            raise ProviderConfigError("provider:prepare_output_changed")
        return descriptor
    except ProviderConfigError:
        if descriptor >= 0:
            os.close(descriptor)
        raise
    except OSError as exc:
        if descriptor >= 0:
            os.close(descriptor)
        raise ProviderConfigError("provider:prepare_output_unavailable") from exc
    finally:
        if parent >= 0:
            os.close(parent)


def _preflight_output(path: Path) -> tuple[str, tuple[int, int] | None]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        parent, _parent_info = _open_chain(path.parent, owned_final=False)
        os.close(parent)
        return "empty", None
    except OSError as exc:
        raise ProviderConfigError("provider:prepare_output_unavailable") from exc
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise ProviderConfigError("provider:prepare_output_type")
    descriptor = _open_output(path, create=False, expected=(info.st_dev, info.st_ino))
    opened = os.fstat(descriptor)
    try:
        names = set(os.listdir(descriptor))
    finally:
        os.close(descriptor)
    if not names:
        return "empty", (opened.st_dev, opened.st_ino)
    if names == MANAGED_OUTPUTS:
        return "replay", (opened.st_dev, opened.st_ino)
    if names < MANAGED_OUTPUTS:
        raise ProviderConfigError("provider:prepare_output_incomplete")
    raise ProviderConfigError("provider:prepare_output_not_dedicated")


def _validate_state(path: Path, *, initial: bool) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        parent, _parent_info = _open_chain(path.parent, owned_final=False)
        os.close(parent)
        return
    except OSError as exc:
        raise ProviderConfigError("provider:prepare_state_unavailable") from exc
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise ProviderConfigError("provider:prepare_state_path")
    descriptor, opened = _open_chain(path)
    try:
        _directory_info(opened, final=True, private=True)
        if initial and os.listdir(descriptor):
            raise ProviderConfigError("provider:prepare_state_not_empty")
    finally:
        os.close(descriptor)


def _git(root: Path, *arguments: str) -> str:
    from .nextgen_policy import _git as policy_git

    return policy_git(root, *arguments)


def _marker_bytes(root: Path, program_id: str) -> bytes:
    return canonical({"schema_version": SCHEMA_VERSION, "program_id": program_id,
                      "root": str(root), "fixture": False})


def _new_fixture(root: Path, branch: str, program_id: str) -> None:
    parent = -1
    try:
        parent, _info = _open_chain(root.parent, owned_final=False)
        os.mkdir(root.name, 0o700, dir_fd=parent)
    except OSError as exc:
        raise ProviderConfigError("provider:prepare_fixture_create") from exc
    finally:
        if parent >= 0:
            os.close(parent)
    try:
        _git(root, "init", "-q", "-b", branch)
        atomic_write_bytes(root / MARKER, _marker_bytes(root, program_id), workspace=root,
                           mode=0o644, expect_missing=True)
        atomic_write_bytes(root / SEED, SEED_BYTES, workspace=root, mode=0o644,
                           expect_missing=True, create_parents=True)
        _git(root, "add", "--", MARKER, SEED)
        _git(root, "-c", "user.name=NextGen Preparation", "-c", "user.email=preparation@localhost",
             "-c", "commit.gpgSign=false", "commit", "-q", "-m", "Prepare offline provider fixture")
    except (OSError, WorkError, ToolError) as exc:
        raise ProviderConfigError("provider:prepare_fixture_create") from exc


def _created_fixture_shape(root: Path, program_id: str) -> None:
    if stat.S_IMODE(root.lstat().st_mode) != 0o700 \
            or _git(root, "rev-list", "--count", "HEAD") != "1" \
            or _git(root, "ls-tree", "-r", "--name-only", "HEAD").splitlines() != sorted([MARKER, SEED]):
        raise ProviderConfigError("provider:prepare_fixture_not_created")
    try:
        binding = prebind_root(root, program_id=program_id,
                               branch=_git(root, "symbolic-ref", "--quiet", "--short", "HEAD"))
        marker = safe_rooted_path(binding, MARKER, allow_missing=False, must_exist=True)
        seed = safe_rooted_path(binding, SEED, allow_missing=False, must_exist=True)
        if marker.read_bytes() != _marker_bytes(root, program_id) or seed.read_bytes() != SEED_BYTES:
            raise ProviderConfigError("provider:prepare_fixture_not_created")
    except (OSError, WorkError) as exc:
        raise ProviderConfigError("provider:prepare_fixture_not_created") from exc


def _probe(source: Path, branch: str, program_id: str, task_id: str, target: str,
           content: Any, seconds: float, route: ProviderRoute, *, sha: str = "0" * 40,
           tree: str = "0" * 40, decision_ref: str = DECISION_REF,
           target_edit: ProviderTargetEdit | None = None) -> ProviderComposition:
    if not isinstance(target, str) or any(char in target for char in "*?[]") or _protected(target):
        raise ProviderConfigError("provider:prepare_target")
    return ProviderComposition(
        source_repository=str(source), branch=branch, base_sha=sha, base_tree=tree,
        program_id=program_id, task_id=task_id, target=target, content=content,
        seconds=seconds, decision_ref=decision_ref, config_digest="0" * 64, primary=route,
        target_edit=target_edit,
    )


def _target_edit_json(target_edit: ProviderTargetEdit) -> dict[str, Any]:
    return {
        "format": target_edit.format, "source_sha256": target_edit.source_sha256,
        "steps": target_edit.steps, "cycles": target_edit.cycles,
        "builder_calls": target_edit.builder_calls,
        "technical_calls": target_edit.technical_calls, "client_calls": target_edit.client_calls,
    }


def _targeted_builder_protocol(composition: ProviderComposition) -> dict[str, Any]:
    """Derive the sole targeted read→write→finish contract from typed input."""
    target_edit = composition.target_edit
    if target_edit is None:
        raise ProviderConfigError("provider:target_edit_binding")
    roles = {item.role: item.limit for item in composition.call_entitlements}
    content_bytes = composition.content.encode("utf-8")
    payload_steps = composition.executor_payload()["limits"]["steps"]
    if composition.budget.steps != 5 or composition.budget.cycles != 1 \
            or roles != {"builder": 3, "technical": 1, "client": 1} or payload_steps != 3:
        raise ProviderConfigError("provider:target_edit_budget")
    return {
        "task_shape": "targeted-read-write-finish",
        "target_edit_actions": ["read", "write", "finish"],
        "target": composition.target,
        "target_bytes": len(content_bytes),
        "target_sha256": hashlib.sha256(content_bytes).hexdigest(),
        "write_content": "exact-bounded-utf8-replacement-bytes",
        "write_scope": "same-existing-target-only",
        "minimum_builder_provider_calls": 3,
        "builder_provider_call_limit": roles["builder"],
        "builder_payload_steps": payload_steps,
        "ordinary_read_write_finish_minimum_builder_calls": 3,
        "ordinary_read_write_finish_supported": True,
        "ordinary_read_write_claimed": False,
        "read_before_write_required_by_intent": True,
        "full_current_target_read_required": True,
        "stale_or_changed_target_rejected_before_write_and_finish": True,
        "execution": "future-separate-owner-ack-only",
        "provider_health_claimed": False,
    }


def _live_ack_values(composition: ProviderComposition, command: list[str]) -> dict[str, Any]:
    """Build the sole legacy or conditional targeted future-ACK comparison shape."""
    values = {
        "source_repository": composition.source_repository, "branch": composition.branch,
        "base_sha": composition.base_sha, "base_tree": composition.base_tree,
        "target": composition.target,
        "budget": {"seconds": composition.seconds, "steps": composition.budget.steps,
                   "cycles": composition.budget.cycles},
        "route_sha256": composition.route_digest,
        "config_digest": composition.config_digest,
        "command": command,
    }
    if composition.target_edit is not None:
        values["target_edit"] = {
            **_target_edit_json(composition.target_edit),
            "builder_protocol": _targeted_builder_protocol(composition),
        }
    return values


def _owner_ack_contract(composition: ProviderComposition, command: list[str],
                        proposal_ack_id: str) -> dict[str, Any]:
    values = _live_ack_values(composition, command)
    required_fields = [
        "format", "ack_id", "source_repository", "branch", "base_sha", "base_tree",
        "target", "budget", "route_sha256", "config_digest", "one_time", "command",
    ]
    if composition.target_edit is not None:
        required_fields.append("target_edit")
    return {
        "format": "nextgen.provider-live-ack-contract.v1",
        "required_ack_format": ACK_FORMAT,
        "required_fields": required_fields,
        "ack_id": proposal_ack_id,
        **values,
        # Not a boolean: this nested constraint is deliberately not an ACK sample.
        "one_time": "required-true",
    }


def _composition_bytes(probe: ProviderComposition) -> bytes:
    raw = {
        "format": CONFIG_FORMAT, "source_repository": probe.source_repository,
        "branch": probe.branch, "base_sha": probe.base_sha, "base_tree": probe.base_tree,
        "program_id": probe.program_id, "task_id": probe.task_id, "target": probe.target,
        "content": probe.content, "seconds": probe.seconds, "decision_ref": probe.decision_ref,
    }
    if probe.target_edit is not None:
        raw["target_edit"] = _target_edit_json(probe.target_edit)
    return canonical(raw)


def _quoted(value: str) -> str:
    # JSON's basic string escapes are valid TOML basic string escapes.
    return json.dumps(value, ensure_ascii=True)


def _harness_bytes(route: ProviderRoute) -> bytes:
    return ("\n".join((
        "[model]", "base_url = " + _quoted(route.base_url), "model = " + _quoted(route.model),
        "key_file = " + _quoted(route.key_file), "timeout = " + repr(route.timeout),
        "retry_max = 0", "retry_base_s = 0.01", "empty_retries = 0",
        "stream = false", "vision = false", "",
    ))).encode("utf-8")


def _file_fingerprint(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
            info.st_mode, info.st_uid, info.st_gid, info.st_nlink)


def _publish(descriptor: int, name: str, raw: bytes) -> tuple[bytes, tuple[int, ...]]:
    if name not in MANAGED_OUTPUTS:
        raise ProviderConfigError("provider:prepare_output_name")
    opened = -1
    created = False
    try:
        try:
            opened = os.open(name, os.O_RDONLY | _FLAGS, dir_fd=descriptor)
        except FileNotFoundError:
            opened = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FLAGS,
                             0o600, dir_fd=descriptor)
            created = True
            view = memoryview(raw)
            written = 0
            while written < len(view):
                count = os.write(opened, view[written:])
                if count <= 0:
                    raise ProviderConfigError("provider:prepare_output_write")
                written += count
            os.fsync(opened)
        info = os.fstat(opened)
        if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) \
                or info.st_uid != _current_uid() or info.st_nlink != 1 \
                or stat.S_IMODE(info.st_mode) != 0o600:
            raise ProviderConfigError("provider:prepare_output_private_required")
        if not created:
            if info.st_size != len(raw):
                raise ProviderConfigError("provider:prepare_output_conflict")
            chunks = []
            remaining = len(raw) + 1
            while remaining:
                chunk = os.read(opened, min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            if b"".join(chunks) != raw:
                raise ProviderConfigError("provider:prepare_output_conflict")
        latest = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
        if _file_fingerprint(latest) != _file_fingerprint(info):
            raise ProviderConfigError("provider:prepare_output_changed")
        os.fsync(descriptor)
        return raw, _file_fingerprint(latest)
    except ProviderConfigError:
        raise
    except OSError as exc:
        raise ProviderConfigError("provider:prepare_output_unavailable") from exc
    finally:
        if opened >= 0:
            os.close(opened)


def _read_published(descriptor: int, name: str, raw: bytes,
                    fingerprint: tuple[int, ...]) -> None:
    """Reopen one pinned output and compare exact bytes and identity, with bounded IO."""
    opened = -1
    try:
        opened = os.open(name, os.O_RDONLY | _FLAGS, dir_fd=descriptor)
        if _file_fingerprint(os.fstat(opened)) != fingerprint:
            raise ProviderConfigError("provider:prepare_output_changed")
        chunks = []
        remaining = len(raw) + 1
        while remaining:
            chunk = os.read(opened, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        if b"".join(chunks) != raw or _file_fingerprint(os.fstat(opened)) != fingerprint:
            raise ProviderConfigError("provider:prepare_output_changed")
        latest = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
        if _file_fingerprint(latest) != fingerprint:
            raise ProviderConfigError("provider:prepare_output_changed")
    except ProviderConfigError:
        raise
    except OSError as exc:
        raise ProviderConfigError("provider:prepare_output_changed") from exc
    finally:
        if opened >= 0:
            os.close(opened)


def _validated(composition_path: Path, harness_path: Path, *, proposal_ack_id: str | None = None,
               upstream_base_sha: str | None = None,
               upstream_base_tree: str | None = None) -> tuple[ProviderComposition, Any]:
    # Resolve the existing public CLI's actual loaders only at this live call edge;
    # importing them here at module import time would be a circular module import.
    from .nextgen_provider_cli import _clean_binding, _composition

    composition = _composition(str(composition_path), str(harness_path))
    binding = _clean_binding(composition)
    NextGenPolicy(provider_grant(composition), max_pending_candidates=1).validate_intent(
        provider_intent(binding, composition))
    target = safe_rooted_path(binding, composition.target)
    if composition.target_edit is None:
        if target.exists() or target.is_symlink():
            raise ProviderConfigError("provider:prepare_target_conflict")
    else:
        composition.validate_source_target(binding.path)
    expected_steps = 4 if composition.target_edit is None else 5
    if proposal_ack_id is None:
        if not composition.offline or composition.fallback is not None \
                or composition.decision_ref != DECISION_REF or composition.budget.steps != expected_steps \
                or composition.budget.cycles != 1:
            raise ProviderConfigError("provider:prepare_offline_only")
    else:
        if composition.offline or composition.fallback is not None \
                or composition.decision_ref != "owner:one-time-live:" + proposal_ack_id \
                or composition.budget.steps != expected_steps or composition.budget.cycles != 1:
            raise ProviderConfigError("provider:prepare_live_proposal_only")
        if upstream_base_sha is None or upstream_base_tree is None:
            raise ProviderConfigError("provider:prepare_live_upstream_required")
        _live_lineage(binding, upstream_base_sha, upstream_base_tree)
    return composition, binding


def _bounded_sha(value: Any, label: str) -> str:
    if not isinstance(value, str) or _SHA_RE(value) is None:
        raise ProviderConfigError("provider:prepare_" + label)
    return value


def _live_lineage(binding: Any, upstream_base_sha: str, upstream_base_tree: str) -> None:
    """Prove only the actual Git lineage; caller-supplied upstream naming is not verified."""
    source = binding.path
    parents = _git(source, "rev-list", "--parents", "-n", "1", "HEAD").split()
    if parents != [binding.base_sha, upstream_base_sha] \
            or _git(source, "rev-parse", upstream_base_sha + "^{commit}") != upstream_base_sha \
            or _git(source, "rev-parse", upstream_base_sha + "^{tree}") != upstream_base_tree \
            or _git(source, "diff", "--name-only", upstream_base_sha, "HEAD", "--") != MARKER:
        raise ProviderConfigError("provider:prepare_live_source_lineage")
    head_entry = _git(source, "ls-tree", "HEAD", "--", MARKER)
    upstream_entry = _git(source, "ls-tree", upstream_base_sha, "--", MARKER)
    if not head_entry.startswith("100644 blob ") \
            or upstream_entry and not upstream_entry.startswith("100644 blob "):
        raise ProviderConfigError("provider:prepare_live_marker_type")
    marker = safe_rooted_path(binding, MARKER, allow_missing=False, must_exist=True)
    if marker.read_bytes() != _marker_bytes(source, binding.program_id):
        raise ProviderConfigError("provider:prepare_live_marker_binding")


def _secret_metadata(route: ProviderRoute) -> dict[str, Any]:
    # This deliberately performs only the existing descriptor/metadata check.
    _check_secret_reference(route.key_file)
    info = os.stat(route.key_file, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) \
            or info.st_uid != _current_uid() or info.st_nlink != 1 \
            or stat.S_IMODE(info.st_mode) != 0o600 or not 0 < info.st_size <= 65536:
        raise ProviderConfigError("provider:private_secret_file_required")
    return {"type": "regular-file", "mode": "0600", "uid": info.st_uid,
            "bytes": info.st_size, "nlink": info.st_nlink, "content_read": False}


def _validate_proposal_ack_path(path: Path) -> None:
    # A pre-existing path is never opened: only a fresh future ACK can satisfy it.
    if path.exists() or path.is_symlink():
        raise ProviderConfigError("provider:prepare_proposal_ack_exists")
    parent, _info = _open_chain(path.parent, owned_final=False)
    os.close(parent)


def _live_command(composition_path: Path, harness_path: Path, state: Path, ack_path: Path) -> list[str]:
    from .nextgen_provider_cli import _ack_command

    return _ack_command(SimpleNamespace(
        command="run-once", composition=str(composition_path), harness_config=str(harness_path),
        state_dir=str(state), live_ack=str(ack_path), resume=False,
    ))


def prepare_once(arguments: Any) -> dict[str, Any]:
    return _prepare(arguments, live=False)


def prepare_live_once(arguments: Any) -> dict[str, Any]:
    """Create/replay a proposal only; never read/create an ACK or resolve credentials."""
    return _prepare(arguments, live=True)


def _prepare(arguments: Any, *, live: bool) -> dict[str, Any]:
    """Shared offline/proposal chassis; live preparation still creates no provider state."""
    if any(getattr(arguments, name, None) is not None for name in _REJECTED_OPTIONS) \
            or not live and any(getattr(arguments, name, None) is not None for name in _LIVE_ONLY_OPTIONS) \
            or getattr(arguments, "resume", False) or getattr(arguments, "model_verified", False) \
            or getattr(arguments, "pair_reviews", False):
        raise ProviderConfigError("provider:prepare_option_unsupported")
    selected = getattr(arguments, "source_repository", None)
    fixture = getattr(arguments, "fixture_root", None)
    target_edit_source_sha256 = getattr(arguments, "target_edit_source_sha256", None)
    if target_edit_source_sha256 is not None and (selected is None or fixture is not None):
        raise ProviderConfigError("provider:prepare_target_edit_source_required")
    if live and (selected is None or fixture is not None) \
            or not live and (selected is None) == (fixture is None):
        raise ProviderConfigError("provider:prepare_source_selection")
    source = _path(selected if selected is not None else fixture, "source_path")
    output = _path(getattr(arguments, "output_dir", None), "output_path")
    state = _path(getattr(arguments, "state_dir", None), "state_path")
    if _related(source, output) or _related(source, state) or _related(output, state):
        raise ProviderConfigError("provider:prepare_paths_overlap")
    branch = getattr(arguments, "branch", None)
    if not isinstance(branch, str) or _REVIEW_BRANCH.fullmatch(branch) is None:
        raise ProviderConfigError("provider:prepare_branch")
    program_id = _identifier(getattr(arguments, "program_id", None), "program_id")
    task_id = _identifier(getattr(arguments, "task_id", None), "task_id")
    seconds = _number(getattr(arguments, "seconds", None), "seconds")
    decision_ref = DECISION_REF
    proposal_ack_id = None
    proposal_ack_path = None
    upstream_base_sha = None
    upstream_base_tree = None
    if live:
        if seconds > 30:
            raise ProviderConfigError("provider:prepare_seconds")
        proposal_ack_id = getattr(arguments, "proposal_ack_id", None)
        if not isinstance(proposal_ack_id, str) or _ACK_ID_RE(proposal_ack_id) is None:
            raise ProviderConfigError("provider:prepare_proposal_ack_id")
        decision_ref = "owner:one-time-live:" + proposal_ack_id
        proposal_ack_path = _path(getattr(arguments, "proposal_ack_path", None), "proposal_ack_path")
        if any(_related(proposal_ack_path, path) for path in (source, output, state)):
            raise ProviderConfigError("provider:prepare_paths_overlap")
        _validate_proposal_ack_path(proposal_ack_path)
        upstream_base_sha = _bounded_sha(getattr(arguments, "upstream_base_sha", None), "upstream_base_sha")
        upstream_base_tree = _bounded_sha(getattr(arguments, "upstream_base_tree", None), "upstream_base_tree")
    target_edit = None if target_edit_source_sha256 is None else ProviderTargetEdit(
        TARGET_EDIT_FORMAT, target_edit_source_sha256, 5, 1, 3, 1, 1,
    )
    route = ProviderRoute(getattr(arguments, "base_url", None), getattr(arguments, "model", None),
                          getattr(arguments, "key_file", None), seconds, offline=not live)
    # Metadata/descriptor validation only: no key bytes are read by either command.
    key_metadata = _secret_metadata(route) if live else None
    if not live:
        _check_secret_reference(route.key_file)
    probe = _probe(source, branch, program_id, task_id, getattr(arguments, "target", None),
                   getattr(arguments, "content", None), seconds, route, decision_ref=decision_ref,
                   target_edit=target_edit)
    if fixture is not None and (probe.target in {MARKER, SEED, "harness", "harness/tests"}
                                or probe.target.startswith(MARKER + "/")
                                or probe.target.startswith(SEED + "/")):
        raise ProviderConfigError("provider:prepare_target_conflict")
    output_kind, output_identity = _preflight_output(output)
    initial = output_kind == "empty"
    _validate_state(state, initial=initial)
    creating = fixture is not None
    if creating and source.exists() and not initial and output_kind != "replay":
        raise ProviderConfigError("provider:prepare_fixture_exists")
    if creating and source.exists() and initial:
        raise ProviderConfigError("provider:prepare_fixture_exists")
    if creating and source.is_symlink():
        raise ProviderConfigError("provider:prepare_fixture_exists")
    if creating and not source.exists() and output_kind == "replay":
        raise ProviderConfigError("provider:prepare_fixture_missing")

    if creating and not source.exists():
        _new_fixture(source, branch, program_id)
    elif creating:
        _created_fixture_shape(source, program_id)
    _source_descriptor, source_info = _open_chain(source)
    os.close(_source_descriptor)
    if (creating or live or probe.target_edit is not None) and stat.S_IMODE(source_info.st_mode) != 0o700:
        raise ProviderConfigError("provider:prepare_private_directory")
    binding = prebind_root(source, program_id=program_id, branch=branch)
    probe = _probe(source, branch, program_id, task_id, probe.target, probe.content,
                   seconds, route, sha=binding.base_sha,
                   tree=_git(source, "rev-parse", "HEAD^{tree}"), decision_ref=decision_ref,
                   target_edit=target_edit)
    # Reuse the public composition's actual source/base/tree/cleanliness checks before writes.
    from .nextgen_provider_cli import _clean_binding
    binding = _clean_binding(probe)
    if live:
        assert proposal_ack_id is not None and upstream_base_sha is not None \
            and upstream_base_tree is not None
        _live_lineage(binding, upstream_base_sha, upstream_base_tree)
    NextGenPolicy(provider_grant(probe), max_pending_candidates=1).validate_intent(
        provider_intent(binding, probe))
    target = safe_rooted_path(binding, probe.target)
    if probe.target_edit is None:
        if target.exists() or target.is_symlink():
            raise ProviderConfigError("provider:prepare_target_conflict")
    else:
        probe.validate_source_target(source)

    composition_raw = _composition_bytes(probe)
    harness_raw = _harness_bytes(route)
    validation = {} if not live else {
        "proposal_ack_id": proposal_ack_id, "upstream_base_sha": upstream_base_sha,
        "upstream_base_tree": upstream_base_tree,
    }
    descriptor = _open_output(output, create=True, expected=output_identity)
    publications = {}
    try:
        publications["composition.json"] = _publish(descriptor, "composition.json", composition_raw)
        publications["harness.toml"] = _publish(descriptor, "harness.toml", harness_raw)
        composition_path = output / "composition.json"
        harness_path = output / "harness.toml"
        composition, binding = _validated(composition_path, harness_path, **validation)
        if _composition_bytes(composition) != composition_raw \
                or _harness_bytes(composition.primary) != harness_raw:
            raise ProviderConfigError("provider:prepare_output_changed")
        files = []
        for name, kind, raw in (("composition.json", "canonical-json", composition_raw),
                                ("harness.toml", "toml", harness_raw)):
            info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            files.append({"path": str(output / name), "type": kind, "mode": "0600",
                          "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
                raise ProviderConfigError("provider:prepare_output_private_required")
        content_bytes = composition.content.encode("utf-8")
        report = {
            "format": PREPARATION_FORMAT, "command": "prepare-once", "status": "prepared",
            "offline": True, "decision_ref": DECISION_REF,
            "provider_transport": "literal-loopback-mock", "provider_calls": 0,
            "model_verified": False, "model_health_verified": False,
            "provider_readiness_verified": False, "credentials_read": False,
            "live_admission_granted": False,
            "live_admission": "not-given-separate-owner-live-flow-required",
            "candidate_created": False, "state_created_by_prepare": False,
            "source_repository": composition.source_repository, "source_branch": composition.branch,
            "source_kind": "new-private-git-fixture" if creating else "existing-prebound-source",
            "source_sha": composition.base_sha, "source_tree_sha256": composition.base_tree,
            "source_marker": MARKER, "source_marker_fixture": False,
            "source_marker_sha256": binding.marker_sha256,
            "program_id": composition.program_id, "task_id": composition.task_id,
            "target": composition.target, "target_bytes": len(content_bytes),
            "target_sha256": hashlib.sha256(content_bytes).hexdigest(),
            "budget": {"seconds": composition.seconds, "steps": composition.budget.steps,
                       "cycles": composition.budget.cycles},
            "config_digest": composition.config_digest, "route_sha256": composition.route_digest,
            "primary_route": {**composition.primary.as_dict(), "offline": True},
            "composition_path": str(composition_path), "harness_config_path": str(harness_path),
            "state_dir": str(state), "report_path": str(output / "prepare-report.json"),
            "files": files,
        }
        if composition.target_edit is not None:
            report["target_edit"] = _target_edit_json(composition.target_edit)
        if live:
            assert proposal_ack_id is not None and proposal_ack_path is not None \
                and upstream_base_sha is not None and upstream_base_tree is not None \
                and key_metadata is not None
            future_command = _live_command(composition_path, harness_path, state, proposal_ack_path)
            roles = {item.role: item.limit for item in composition.call_entitlements}
            if composition.target_edit is None:
                builder_protocol = {
                    "task_shape": "literal-write-then-finish", "literal_actions": ["write", "finish"],
                    "minimum_builder_provider_calls": 2,
                    "builder_provider_call_limit": roles["builder"],
                    "builder_payload_steps": composition.executor_payload()["limits"]["steps"],
                    "two_action_shape_fits_builder_allowance": roles["builder"] >= 2,
                    "ordinary_read_write_finish_minimum_builder_calls": 3,
                    "ordinary_read_write_finish_supported": False,
                    "read_before_write_required_by_intent": False,
                    "ordinary_read_write_claimed": False,
                }
            else:
                builder_protocol = _targeted_builder_protocol(composition)
            owner_ack_contract = _owner_ack_contract(
                composition, future_command, proposal_ack_id,
            )
            report = {
                "format": LIVE_PROPOSAL_FORMAT, "proposal_command": "prepare-live-once",
                "command": future_command, "status": "ready-for-owner-ack",
                "offline": False, "decision_ref": decision_ref,
                "provider_transport": "configured-openai-compatible", "provider_calls": 0,
                "ready_for_owner_ack": True, "model_verified": False,
                "model_health_verified": False, "provider_readiness_verified": False,
                "credentials_read": False, "live_admission_granted": False,
                "live_admission": "required-separate-owner-ack-not-created-not-consumed",
                "candidate_created": False, "state_created_by_prepare": False,
                "ack_created_by_prepare": False, "ack_read_by_prepare": False,
                "source_repository": composition.source_repository, "source_branch": composition.branch,
                "source_kind": "existing-private-binding", "source_sha": composition.base_sha,
                "source_tree_sha256": composition.base_tree,
                "upstream_base_sha": upstream_base_sha, "upstream_base_tree": upstream_base_tree,
                "source_base_relation": "direct-parent-marker-only", "source_delta": [MARKER],
                "source_marker": MARKER, "source_marker_fixture": False,
                "source_marker_sha256": binding.marker_sha256,
                "program_id": composition.program_id, "task_id": composition.task_id,
                "target": composition.target, "target_bytes": len(content_bytes),
                "target_sha256": hashlib.sha256(content_bytes).hexdigest(),
                "budget": {"seconds": composition.seconds, "steps": composition.budget.steps,
                           "cycles": composition.budget.cycles},
                "call_entitlements": {"roles": roles, "total": sum(roles.values())},
                "builder_protocol": builder_protocol,
                "config_digest": composition.config_digest, "route_sha256": composition.route_digest,
                "primary_route": {
                    **composition.primary.as_dict(), "offline": False,
                    "key_file_metadata": key_metadata,
                },
                "composition_path": str(composition_path), "harness_config_path": str(harness_path),
                "state_dir": str(state), "report_path": str(output / "prepare-report.json"),
                "proposal_ack_id": proposal_ack_id, "proposal_ack_path": str(proposal_ack_path),
                "owner_ack_contract": owner_ack_contract,
                "files": files,
            }
        if composition.target_edit is not None:
            report["target_edit"] = _target_edit_json(composition.target_edit)
        report_raw = canonical(report)
        if len(report_raw) > 65536:
            raise ProviderConfigError("provider:prepare_report_bounds")
        publications["prepare-report.json"] = _publish(descriptor, "prepare-report.json", report_raw)
        saved, saved_raw, _saved_path = read_private_json(output / "prepare-report.json")
        if saved != report or saved_raw != report_raw:
            raise ProviderConfigError("provider:prepare_report_readback")
        final_composition, final_binding = _validated(composition_path, harness_path, **validation)
        if final_composition != composition or final_binding != binding:
            raise ProviderConfigError("provider:prepare_output_changed")
        report_binding = (
            report["config_digest"], report["route_sha256"], report["source_repository"],
            report["source_branch"], report["source_sha"], report["source_tree_sha256"],
            report["target"], report["target_bytes"], report["target_sha256"],
        )
        final_binding_fields = (
            final_composition.config_digest, final_composition.route_digest,
            final_composition.source_repository, final_composition.branch,
            final_composition.base_sha, final_composition.base_tree, final_composition.target,
            len(final_composition.content.encode("utf-8")),
            hashlib.sha256(final_composition.content.encode("utf-8")).hexdigest(),
        )
        if report_binding != final_binding_fields:
            raise ProviderConfigError("provider:prepare_output_changed")
        # Agreement is established at this final validated point, not guaranteed
        # after return against a same-owner writer or across the whole filesystem.
        for name, (raw, fingerprint) in publications.items():
            _read_published(descriptor, name, raw, fingerprint)
    finally:
        os.close(descriptor)
    return report


__all__ = ["LIVE_PROPOSAL_FORMAT", "PREPARATION_FORMAT", "prepare_live_once", "prepare_once"]
