"""Exclusive, sanitized diagnostics for one allocated transport failure.

A completed HTTP exchange is not a validated model answer.  This module never
records request/response payloads, exception text, paths, headers or provider
identities, and it never authorizes another attempt.  The trusted allocation
receipt path is only a parent-directory anchor; the receipt itself is not read
or modified here.
"""
from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import math
import os
import re
import stat
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

# Keep the legacy symbol available to existing observation probes; production
# publication below uses the narrower descriptor-pinned primitive.
from .atomic_write import (
    ConflictError, atomic_write_bytes, file_identity, _open_dir_chain, _write_all_fd,
)
from .model import (
    GenerationProbe, ModelUnavailable, ProviderCallBudget, ProviderCallLimit,
    validate_provider_call_receipt,
)

_LIBC = ctypes.CDLL(None, use_errno=True)
_NATIVE_RENAMEAT2 = getattr(_LIBC, "renameat2", None)
if _NATIVE_RENAMEAT2 is not None:
    _NATIVE_RENAMEAT2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    _NATIVE_RENAMEAT2.restype = ctypes.c_int
_RENAME_NOREPLACE = 1

FORMAT = "nextgen.provider-transport-failure.v1"
MAX_RECORD_BYTES = 4096
MAX_ATTEMPT_ORDINAL = 1000
MAX_RETRY_AFTER_SECONDS = 7.0 * 24.0 * 60.0 * 60.0
MAX_OBSERVED_AT_UNIX_S = 253402300799

_KINDS = frozenset({
    "model_unavailable", "access_denied", "not_found", "http_429", "rate_limited",
    "quota_exhausted", "server_error", "http_error", "timeout", "connection_refused",
    "connection_lost", "stream_partial", "stream_truncated",
})
_CONFIG_REFUSALS = frozenset({"access_denied", "quota_exhausted", "not_found", "http_error"})
_ROLE = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
_OBSERVATION_ERRORS = frozenset({"projection_failed", "collision", "write_failed"})
_RECOVERY_STATES = frozenset({"unknown_state_reconcile_required", "canonical_attempt_preserved"})


class _RecoveryPersistenceError(Exception):
    def __init__(self, recovery_state: str) -> None:
        self.recovery_state = recovery_state if recovery_state in _RECOVERY_STATES else "unknown_state_reconcile_required"


def _field(value: object, name: str, default: object = None) -> object:
    try:
        return getattr(value, name)
    except Exception:
        # Diagnostic projection must not turn an unexpected getter into an
        # untyped replacement failure or manufacture transport/provider usage.
        return default


_STREAM_RESPONSE_KINDS = frozenset({"stream_partial", "stream_truncated"})
_FORCE_USAGE_UNKNOWN_KINDS = frozenset({"server_error", *_STREAM_RESPONSE_KINDS})


@dataclass(frozen=True)
class _FailureView:
    kind: str
    http_status: int | None
    retry_after_seconds: float | None
    usage_uncertain: bool


def _bounded_number(value: object, maximum: int) -> int | float | None:
    # math.isfinite invokes float coercion for giant ints and can itself raise
    # OverflowError. Exact ints have native finite ordering; only floats need it.
    if type(value) is int:
        return value if 0 <= value <= maximum else None
    if type(value) is float and math.isfinite(value) and 0 <= value <= maximum:
        return value
    return None


def _failure_view(failure: ModelUnavailable) -> _FailureView:
    # Read every untrusted field once, with the same conservative view shared by
    # persistence, observation exceptions, and the public probe actor interface.
    raw_kind = _field(failure, "kind")
    kind = raw_kind if type(raw_kind) is str and raw_kind in _KINDS else "unknown"
    raw_status = _field(failure, "status")
    status = raw_status if type(raw_status) is int and 100 <= raw_status <= 599 else None
    raw_uncertain = _field(failure, "usage_uncertain")
    uncertain = raw_uncertain if type(raw_uncertain) is bool else True
    if kind in _FORCE_USAGE_UNKNOWN_KINDS or status is not None and 500 <= status <= 599:
        uncertain = True
    raw_retry_after = _field(failure, "retry_after_s")
    bounded_retry = _bounded_number(raw_retry_after, int(MAX_RETRY_AFTER_SECONDS))
    retry_after = float(bounded_retry) if bounded_retry is not None else None
    return _FailureView(kind, status, retry_after, uncertain)


def _observed_at() -> int | None:
    try:
        value = time.time()
    except Exception:
        return None
    bounded = _bounded_number(value, MAX_OBSERVED_AT_UNIX_S)
    return int(bounded) if bounded is not None else None


class TransportFailureObservationError(ModelUnavailable):
    """Terminal typed failure when original evidence cannot be persisted.

    Original transport semantics needed by callers are sanitized and retained,
    but observation failure itself is never retry/fallback authority.
    """

    def __init__(self, failure: ModelUnavailable, observation_error: str,
                 recovery_state: str = "unknown_state_reconcile_required") -> None:
        if observation_error not in _OBSERVATION_ERRORS:
            observation_error = "projection_failed"
        self.code = "provider_transport_failure_observation"
        self.observation_error = observation_error
        self.recovery_state = recovery_state if recovery_state in _RECOVERY_STATES else "unknown_state_reconcile_required"
        self.model_verified = False
        # In-memory only: existing fallback translators may clear __cause__.
        # The original object is never projected into the persisted record.
        self.original_failure = failure
        view = _failure_view(failure)
        super().__init__(
            usage_uncertain=view.usage_uncertain,
            status=view.http_status,
            kind=view.kind,
            retry_after_s=view.retry_after_seconds,
            reason=f"{self.code}:{observation_error}",
        )

    @property
    def fallback_allowed(self) -> bool:
        return False

    @property
    def retryable(self) -> bool:
        return False

    def strict_budget_error(self) -> TransportFailureObservationError:
        return self

    def with_usage_uncertainty(self, uncertain: bool) -> TransportFailureObservationError:
        return self


def _integer(snapshot: dict, name: str, maximum: int) -> int:
    value = snapshot.get(name)
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError("provider_transport_failure:counter")
    return value


def _allocation(snapshot: object) -> dict[str, object]:
    if type(snapshot) is not dict:
        raise ValueError("provider_transport_failure:snapshot")
    role = snapshot.get("role")
    if type(role) is not str or _ROLE.fullmatch(role) is None:
        raise ValueError("provider_transport_failure:role")
    limit = _integer(snapshot, "limit", MAX_ATTEMPT_ORDINAL)
    reserved = _integer(snapshot, "reserved_attempts", limit)
    started = _integer(snapshot, "transport_started", reserved)
    completed = _integer(snapshot, "transport_completed", started)
    incomplete = _integer(snapshot, "transport_incomplete", started)
    blocked = _integer(snapshot, "blocked_attempts", 1_000_000)
    remaining = _integer(snapshot, "remaining_allocation", limit)
    if limit < 1 or reserved < 1 or started < 1 or incomplete != started - completed \
            or remaining != limit - reserved:
        raise ValueError("provider_transport_failure:inconsistent")
    return {
        "role": role,
        "limit": limit,
        "reserved_attempts": reserved,
        "transport_started": started,
        "transport_completed": completed,
        "transport_incomplete": incomplete,
        "blocked_attempts": blocked,
        "remaining_allocation": remaining,
    }


def _record(
    failure: ModelUnavailable,
    snapshot: object,
    attempt_ordinal: object,
    response_observed: object,
) -> dict[str, object]:
    if type(attempt_ordinal) is not int or not 1 <= attempt_ordinal <= MAX_ATTEMPT_ORDINAL:
        raise ValueError("provider_transport_failure:ordinal")
    allocation = _allocation(snapshot)
    if attempt_ordinal > allocation["reserved_attempts"]:
        raise ValueError("provider_transport_failure:ordinal")
    view = _failure_view(failure)
    uncertain = view.usage_uncertain
    kind = view.kind
    status = view.http_status
    retry_after = view.retry_after_seconds
    if uncertain:
        eligibility = "owner_reconcile_and_new_ack_required"
    elif kind in _CONFIG_REFUSALS:
        eligibility = "configuration_refusal_no_retry"
    else:
        eligibility = "no_automatic_retry"
    return {
        "format": FORMAT,
        "attempt_ordinal": attempt_ordinal,
        "allocation": allocation,
        "kind": kind,
        "http_status": status,
        "retry_after_seconds": retry_after,
        "observed_at_unix_s": _observed_at(),
        "usage_uncertain": uncertain,
        # Only the transport boundary supplies this proof. Status and stream
        # kind cannot create it; an exact Boolean preserves genuine responses
        # without a status, while missing/invalid evidence is explicitly null.
        "response_field_observed": response_observed if type(response_observed) is bool else None,
        "model_verified": False,
        "next_attempt_authorization": "owner_reconcile_and_new_ack_required",
        "new_attempt_exact_bindings": ["source", "config", "target", "argv"],
        "retry_eligibility": eligibility,
        "automatic_retry": "forbidden",
        "retry_after_hint_only": retry_after is not None,
    }


_RECORD_FIELDS = frozenset({
    "format", "attempt_ordinal", "allocation", "kind", "http_status",
    "retry_after_seconds", "observed_at_unix_s", "usage_uncertain",
    "response_field_observed", "model_verified", "next_attempt_authorization",
    "new_attempt_exact_bindings", "retry_eligibility", "automatic_retry",
    "retry_after_hint_only",
})
_RECORD_KINDS = _KINDS | {"unknown"}


def _validate_persisted_record(
    value: object, snapshot: object, attempt_ordinal: object, *,
    include_recovery_timing: bool = False,
) -> dict[str, object]:
    """Validate and minimally project a record against its allocation lineage.

    The final receipt may describe later reservations, but every counter observed
    in the attempt snapshot must be a possible prefix of that final snapshot.
    Nothing in this projection authorizes a retry or upgrades model evidence.
    """
    try:
        if type(value) is not dict or set(value) != _RECORD_FIELDS \
                or value.get("format") != FORMAT:
            raise ValueError("provider_transport_failure:record_schema")
        receipt = validate_provider_call_receipt(snapshot)
        if type(attempt_ordinal) is not int \
                or not 1 <= attempt_ordinal <= MAX_ATTEMPT_ORDINAL \
                or value.get("attempt_ordinal") != attempt_ordinal \
                or type(value.get("attempt_ordinal")) is not int:
            raise ValueError("provider_transport_failure:ordinal")
        raw_allocation = value.get("allocation")
        allocation = _allocation(raw_allocation)
        if raw_allocation != allocation or attempt_ordinal > allocation["reserved_attempts"] \
                or allocation["role"] != receipt["role"] \
                or allocation["limit"] != receipt["limit"]:
            raise ValueError("provider_transport_failure:lineage")
        for name in (
            "reserved_attempts", "transport_started", "transport_completed", "blocked_attempts",
        ):
            if allocation[name] > receipt[name]:
                raise ValueError("provider_transport_failure:snapshot")
        if allocation["remaining_allocation"] < receipt["remaining_allocation"] \
                or receipt["transport_incomplete"] < 1:
            raise ValueError("provider_transport_failure:snapshot")

        kind = value.get("kind")
        status = value.get("http_status")
        uncertain = value.get("usage_uncertain")
        response_observed = value.get("response_field_observed")
        observed_at = value.get("observed_at_unix_s")
        if type(kind) is not str or kind not in _RECORD_KINDS \
                or status is not None and (type(status) is not int or not 100 <= status <= 599) \
                or type(uncertain) is not bool \
                or response_observed is not None and type(response_observed) is not bool \
                or observed_at is not None and (
                    type(observed_at) is not int or not 0 <= observed_at <= MAX_OBSERVED_AT_UNIX_S
                ):
            raise ValueError("provider_transport_failure:fields")
        raw_retry = value.get("retry_after_seconds")
        bounded_retry = _bounded_number(raw_retry, int(MAX_RETRY_AFTER_SECONDS))
        if raw_retry is not None and bounded_retry is None:
            raise ValueError("provider_transport_failure:retry_after")
        retry_after = None if bounded_retry is None else float(bounded_retry)
        if not uncertain and (kind in _FORCE_USAGE_UNKNOWN_KINDS
                              or status is not None and 500 <= status <= 599):
            raise ValueError("provider_transport_failure:usage")
        if uncertain:
            eligibility = "owner_reconcile_and_new_ack_required"
        elif kind in _CONFIG_REFUSALS:
            eligibility = "configuration_refusal_no_retry"
        else:
            eligibility = "no_automatic_retry"
        if value.get("model_verified") is not False \
                or value.get("next_attempt_authorization") != "owner_reconcile_and_new_ack_required" \
                or value.get("new_attempt_exact_bindings") != ["source", "config", "target", "argv"] \
                or value.get("retry_eligibility") != eligibility \
                or value.get("automatic_retry") != "forbidden" \
                or type(value.get("retry_after_hint_only")) is not bool \
                or value.get("retry_after_hint_only") != (retry_after is not None):
            raise ValueError("provider_transport_failure:authority")
        # Timing and eligibility are derived only after the complete sealed
        # record has passed the same lineage and authority checks as before.
        # This opt-in view never exposes allocation, identity, path, ACK, or
        # authorization fields and grants neither retry nor budget authority.
        projected = {
            "attempt_ordinal": attempt_ordinal,
            "kind": kind,
            "http_status": status,
            "retry_after_seconds": retry_after,
            "usage_uncertain": uncertain,
            "response_field_observed": response_observed,
        }
        if include_recovery_timing is True:
            projected.update(
                observed_at_unix_s=observed_at,
                retry_after_hint_only=value["retry_after_hint_only"],
                retry_eligibility=eligibility,
            )
        elif include_recovery_timing is not False:
            raise ValueError("provider_transport_failure:recovery_projection")
        return projected
    except (KeyError, TypeError, ValueError, OverflowError):
        # No parser text, stored value, provider path, or allocation detail is
        # suitable for the public inspection error channel.
        raise ValueError("provider_transport_failure:record_invalid") from None


def public_generation_probe(failure: ModelUnavailable) -> GenerationProbe:
    """Project sanitized failure fields for doctor, never opaque exception text.

    The complete/fallback interfaces retain their original exception.  The probe
    actor instead receives typed code/status/retry/uncertainty plus a detail
    assembled solely from those validated values.
    """
    if not isinstance(failure, ModelUnavailable):
        raise TypeError("provider_generation_probe:type")
    view = _failure_view(failure)
    if isinstance(failure, TransportFailureObservationError):
        code = "provider_transport_failure_observation"
        parts = [code, view.kind]
        observation_error = _field(failure, "observation_error")
        if type(observation_error) is str and observation_error in _OBSERVATION_ERRORS:
            parts.append(observation_error)
    elif isinstance(failure, ProviderCallLimit):
        code = "provider_call_limit"
        parts = [code]
    else:
        code = view.kind
        parts = [code]
    if view.http_status is not None:
        parts.append(f"HTTP {view.http_status}")
    if view.retry_after_seconds is not None:
        parts.append(f"Retry-After {view.retry_after_seconds:g}s")
    if view.usage_uncertain:
        parts.append("usage_uncertain")
    return GenerationProbe(
        False,
        ", ".join(parts),
        code=code,
        http_status=view.http_status,
        retry_after_s=view.retry_after_seconds,
        usage_uncertain=view.usage_uncertain,
    )


def _record_path(anchor: Path, attempt_ordinal: int) -> Path:
    receipt_directory = anchor.parent
    if not receipt_directory.name or any(part in {".", ".."} for part in anchor.parts):
        raise ValueError("provider_transport_failure:anchor")
    root = receipt_directory.with_name(receipt_directory.name + ".transport-failures")
    # Distinct receipts have independent ordinals even when they share a review
    # parent. The bounded digest binds the record without copying private paths,
    # provider text, or IDs into this separate diagnostic namespace.
    allocation_digest = hashlib.sha256(os.fsencode(anchor.name)).hexdigest()[:24]
    return root / allocation_digest / f"attempt-{attempt_ordinal:04d}.json"


def _prepare_private_evidence_parent(path: Path) -> tuple[tuple[Path, tuple[int, int]], ...]:
    for directory in (path.parent.parent, path.parent):
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.stat(follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077 \
                or hasattr(os, "getuid") and info.st_uid != os.getuid():
            raise ValueError("provider_transport_failure:evidence_directory")
    identities = []
    for directory in (path.parent.parent.parent, path.parent.parent, path.parent):
        descriptor, root_dev = _open_dir_chain(directory, ())
        try:
            identities.append((directory, _private_identity(descriptor, root_dev)))
        finally:
            os.close(descriptor)
    return tuple(identities)


def _private_identity(descriptor: int, root_dev: int, expected: tuple[int, int] | None = None) -> tuple[int, int]:
    info = os.fstat(descriptor)
    if not stat.S_ISDIR(info.st_mode) or info.st_dev != root_dev \
            or stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.getuid():
        raise ValueError("provider_transport_failure:evidence_directory")
    identity = (info.st_dev, info.st_ino)
    if expected is not None and identity != expected:
        raise ValueError("provider_transport_failure:evidence_directory_replaced")
    return identity


def _verify_private_path(path: Path, expected: tuple[int, int]) -> None:
    descriptor, root_dev = _open_dir_chain(path, ())
    try:
        _private_identity(descriptor, root_dev, expected)
    finally:
        os.close(descriptor)


def _open_private_child(
    parent: int, name: str, root_dev: int, expected: tuple[int, int] | None = None,
) -> tuple[int, tuple[int, int]]:
    try:
        os.mkdir(name, 0o700, dir_fd=parent)
    except FileExistsError:
        pass
    descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    try:
        identity = _private_identity(descriptor, root_dev, expected)
    except Exception:
        os.close(descriptor)
        raise
    return descriptor, identity


def _file_identity(descriptor: int, root_dev: int, expected: tuple[int, int]) -> os.stat_result:
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_dev != root_dev \
            or (info.st_dev, info.st_ino) != expected or info.st_uid != os.getuid() \
            or stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError("provider_transport_failure:file_identity")
    return info


def _read_file_identity(
    descriptor: int, root_dev: int, expected: tuple[int, int, int] | None = None,
) -> os.stat_result:
    """Read-side invariant: private, singly linked regular file on one device."""
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_dev != root_dev \
            or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600 \
            or info.st_nlink != 1 or expected is not None and file_identity(info) != expected:
        raise ValueError("provider_transport_failure:read_file_identity")
    return info


def _assert_path_identity(directory: int, name: str, expected: tuple[int, int]) -> None:
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        raise ValueError("provider_transport_failure:source_alias") from None
    if (info.st_dev, info.st_ino) != expected:
        raise ValueError("provider_transport_failure:source_alias")


def _open_existing_private_child(parent: int, name: str, root_dev: int) -> tuple[int, tuple[int, int]]:
    """Open one existing private directory, with no mkdir or recovery fallback."""
    descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    try:
        return descriptor, _private_identity(descriptor, root_dev)
    except BaseException:
        os.close(descriptor)
        raise


def _read_private_transport_failure(
    anchor: Path, attempt_ordinal: int, expected_receipt: tuple[int, int, int],
) -> bytes | None:
    """Read one receipt-bound existing record without pathname-only TOCTOU checks.

    The returned ``None`` means that the exact derived path was absent after its
    already validated receipt and private namespace were pinned. No directory is
    created, listed, changed, or searched for an alternative record.
    """
    if not isinstance(anchor, Path) or not anchor.is_absolute() \
            or type(attempt_ordinal) is not int \
            or not 1 <= attempt_ordinal <= MAX_ATTEMPT_ORDINAL \
            or type(expected_receipt) is not tuple or len(expected_receipt) != 3 \
            or any(type(item) is not int for item in expected_receipt):
        raise ValueError("provider_transport_failure:read_arguments")
    path = _record_path(anchor, attempt_ordinal)
    root = path.parent.parent
    bucket = path.parent
    base = root.parent
    if base != anchor.parent.parent or root.name != anchor.parent.name + ".transport-failures" \
            or len(bucket.name) != 24 or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError("provider_transport_failure:read_path")
    descriptors: list[int] = []
    failure: BaseException | None = None
    try:
        base_fd, root_dev = _open_dir_chain(base, ())
        descriptors.append(base_fd)
        base_identity = _private_identity(base_fd, root_dev)
        receipt_parent_fd, receipt_parent_identity = _open_existing_private_child(
            base_fd, anchor.parent.name, root_dev,
        )
        descriptors.append(receipt_parent_fd)
        receipt_fd = os.open(
            anchor.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
            dir_fd=receipt_parent_fd,
        )
        descriptors.append(receipt_fd)
        _read_file_identity(receipt_fd, root_dev, expected_receipt)

        def validate_receipt_namespace() -> None:
            for directory, descriptor, expected in (
                (base, base_fd, base_identity),
                (anchor.parent, receipt_parent_fd, receipt_parent_identity),
            ):
                _verify_private_path(directory, expected)
                _private_identity(descriptor, root_dev, expected)
            _read_file_identity(receipt_fd, root_dev, expected_receipt)
            _assert_path_identity(receipt_parent_fd, anchor.name, expected_receipt[:2])

        def require_absent(parent: int, name: str) -> None:
            try:
                os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                return
            raise ValueError("provider_transport_failure:read_path_changed")

        try:
            root_fd, root_identity = _open_existing_private_child(base_fd, root.name, root_dev)
        except FileNotFoundError:
            validate_receipt_namespace()
            require_absent(base_fd, root.name)
            validate_receipt_namespace()
            return None
        descriptors.append(root_fd)

        def validate_root_namespace() -> None:
            validate_receipt_namespace()
            _verify_private_path(root, root_identity)
            _private_identity(root_fd, root_dev, root_identity)

        try:
            bucket_fd, bucket_identity = _open_existing_private_child(root_fd, bucket.name, root_dev)
        except FileNotFoundError:
            validate_root_namespace()
            require_absent(root_fd, bucket.name)
            validate_root_namespace()
            return None
        descriptors.append(bucket_fd)

        def validate_namespace() -> None:
            validate_root_namespace()
            _verify_private_path(bucket, bucket_identity)
            _private_identity(bucket_fd, root_dev, bucket_identity)

        validate_namespace()
        try:
            before = os.stat(path.name, dir_fd=bucket_fd, follow_symlinks=False)
        except FileNotFoundError:
            validate_namespace()
            require_absent(bucket_fd, path.name)
            validate_namespace()
            return None
        if not stat.S_ISREG(before.st_mode) or before.st_dev != root_dev \
                or before.st_uid != os.getuid() or stat.S_IMODE(before.st_mode) != 0o600 \
                or before.st_nlink != 1 or before.st_size > MAX_RECORD_BYTES:
            raise ValueError("provider_transport_failure:read_file_identity")
        expected = file_identity(before)
        target_fd = os.open(
            path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
            dir_fd=bucket_fd,
        )
        descriptors.append(target_fd)
        _read_file_identity(target_fd, root_dev, expected)
        validate_namespace()
        chunks = bytearray()
        while len(chunks) <= MAX_RECORD_BYTES:
            chunk = os.pread(target_fd, MAX_RECORD_BYTES + 1 - len(chunks), len(chunks))
            if not chunk:
                break
            chunks.extend(chunk)
        if len(chunks) > MAX_RECORD_BYTES:
            raise ValueError("provider_transport_failure:record_too_large")
        after = _read_file_identity(target_fd, root_dev, expected)
        if after.st_size != before.st_size or len(chunks) != before.st_size:
            raise ValueError("provider_transport_failure:read_changed")
        _assert_path_identity(bucket_fd, path.name, expected[:2])
        current = os.stat(path.name, dir_fd=bucket_fd, follow_symlinks=False)
        if file_identity(current) != expected or current.st_nlink != 1 \
                or current.st_uid != os.getuid() or stat.S_IMODE(current.st_mode) != 0o600:
            raise ValueError("provider_transport_failure:read_path_changed")
        validate_namespace()
        return bytes(chunks)
    except BaseException as exc:
        failure = exc
        raise
    finally:
        close_failed = False
        for descriptor in reversed(descriptors):
            try:
                os.close(descriptor)
            except OSError:
                close_failed = True
        if close_failed and failure is None:
            raise ValueError("provider_transport_failure:read_close")


def _assert_canonical_fd(descriptor: int, root_dev: int, expected: tuple[int, int], payload: bytes) -> None:
    info = _file_identity(descriptor, root_dev, expected)
    if info.st_size != len(payload):
        raise ValueError("provider_transport_failure:file_size")
    # The retained descriptor pins the written inode. Inspect no more than the
    # allowed payload+1 bytes and require exact full-bytes equality, not a prefix.
    actual = os.pread(descriptor, len(payload) + 1, 0)
    after = os.fstat(descriptor)
    if len(actual) != len(payload) or actual != payload or after.st_size != len(payload):
        raise ValueError("provider_transport_failure:canonical_readback")


def _collision_on_existing(directory: int, name: str) -> None:
    existing = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if stat.S_ISREG(existing.st_mode) and existing.st_nlink == 1:
        raise ConflictError("provider_transport_failure:record_collision")
    raise ValueError("provider_transport_failure:target_type")


def _assert_absent(directory: int, name: str) -> None:
    try:
        os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return
    _collision_on_existing(directory, name)


def _rename_noreplace(
    old_name: str, new_name: str, old_dir_fd: int | None = None, new_dir_fd: int | None = None,
    *, src_dir_fd: int | None = None, dst_dir_fd: int | None = None,
) -> None:
    """Atomic Linux RENAME_NOREPLACE, or an explicit unsupported-state error."""
    if _NATIVE_RENAMEAT2 is None:
        raise ValueError("provider_transport_failure:rename_noreplace_unsupported")
    if src_dir_fd is not None:
        old_dir_fd = src_dir_fd
    if dst_dir_fd is not None:
        new_dir_fd = dst_dir_fd
    if type(old_dir_fd) is not int or type(new_dir_fd) is not int:
        raise ValueError("provider_transport_failure:descriptor")
    source = os.fsencode(old_name)
    destination = os.fsencode(new_name)
    if b"\x00" in source or b"\x00" in destination:
        raise ValueError("provider_transport_failure:path")
    # The descriptor-relative pathnames remain bounded by the fixed attempt
    # format; no quarantine or provider path is derived from error content.
    if len(source) > 255 or len(destination) > 255:
        raise ValueError("provider_transport_failure:path")
    if _NATIVE_RENAMEAT2(
        old_dir_fd, source, new_dir_fd, destination, _RENAME_NOREPLACE,
    ) != 0:
        error = ctypes.get_errno()
        if error in {errno.EEXIST, errno.ENOTEMPTY}:
            # Unlike an earlier collision against an ordinary attempt record, a
            # quarantine collision never authorizes removal or preserved-state.
            raise FileExistsError(error, "provider_transport_failure:quarantine_collision")
        if error in {errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, errno.ENODEV}:
            raise ValueError("provider_transport_failure:rename_noreplace_unsupported")
        raise OSError(error, os.strerror(error))


def _publish_private_exclusive(
    path: Path, payload: bytes,
    expected_namespace: tuple[tuple[Path, tuple[int, int]], ...] | None = None,
) -> None:
    """Publish only byte-and-inode-identical evidence through a private bucket."""
    if type(payload) is not bytes or len(payload) > MAX_RECORD_BYTES:
        raise ValueError("provider_transport_failure:record_too_large")
    root = path.parent.parent
    bucket = path.parent
    base = root.parent
    if any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError("provider_transport_failure:path")
    descriptors: list[int] = []
    bucket_fd = -1
    temp_fd = -1
    target_fd = -1
    temp_identity: tuple[int, int] | None = None
    source_name = ""
    try:
        base_fd, root_dev = _open_dir_chain(base, ())
        descriptors.append(base_fd)
        base_identity = _private_identity(
            base_fd, root_dev, expected_namespace[0][1] if expected_namespace is not None else None,
        )
        root_fd, root_identity = _open_private_child(
            base_fd, root.name, root_dev,
            expected_namespace[1][1] if expected_namespace is not None else None,
        )
        descriptors.append(root_fd)
        bucket_fd, bucket_identity = _open_private_child(
            root_fd, bucket.name, root_dev,
            expected_namespace[2][1] if expected_namespace is not None else None,
        )

        def validate_namespace() -> None:
            _verify_private_path(base, base_identity)
            _verify_private_path(root, root_identity)
            _verify_private_path(bucket, bucket_identity)
            _private_identity(bucket_fd, root_dev, bucket_identity)

        validate_namespace()
        if not hasattr(os, "O_TMPFILE"):
            raise ValueError("provider_transport_failure:anonymous_temp_unsupported")
        temp_fd = os.open(
            ".", os.O_TMPFILE | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=bucket_fd,
        )
        # Seal the new inode before writing any bytes. It is the only source for
        # readback, alias comparison, and restricted cleanup thereafter.
        creation = os.fstat(temp_fd)
        if not stat.S_ISREG(creation.st_mode) or creation.st_uid != os.getuid() \
                or creation.st_dev != root_dev or stat.S_IMODE(creation.st_mode) != 0o600 \
                or creation.st_nlink != 0:
            raise ValueError("provider_transport_failure:file_identity")
        temp_identity = (creation.st_dev, creation.st_ino)
        _file_identity(temp_fd, root_dev, temp_identity)
        source_name = f"/proc/self/fd/{temp_fd}"
        _write_all_fd(temp_fd, payload)
        os.fsync(temp_fd)
        _assert_canonical_fd(temp_fd, root_dev, temp_identity, payload)
        validate_namespace()
        _assert_absent(bucket_fd, path.name)

        try:
            os.link(source_name, path.name, src_dir_fd=bucket_fd, dst_dir_fd=bucket_fd, follow_symlinks=True)
        except FileExistsError:
            _collision_on_existing(bucket_fd, path.name)
        # Keep the canonical original descriptor open across link and errors.
        # No successful link is ever acknowledged by a name-stat-unlink sequence.
        def verify_current_attempt() -> None:
            validate_namespace()
            _file_identity(target_fd, root_dev, temp_identity)
            _assert_path_identity(bucket_fd, path.name, temp_identity)
            _assert_canonical_fd(target_fd, root_dev, temp_identity, payload)

        target_fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                            dir_fd=bucket_fd)
        verify_current_attempt()

        def require_absent_for_recovery(name: str) -> None:
            try:
                os.stat(name, dir_fd=bucket_fd, follow_symlinks=False)
            except FileNotFoundError:
                return
            raise ValueError("provider_transport_failure:recovery_collision")

        try:
            os.fsync(bucket_fd)
        except OSError as sync_error:
            try:
                verify_current_attempt()
            except Exception:
                # A stale True validation is not preservation authority. Recheck
                # the actual encoded original before recovering the expected path.
                _assert_canonical_fd(temp_fd, root_dev, temp_identity, payload)
                validate_namespace()
                try:
                    os.stat(path.name, dir_fd=bucket_fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    # Moving a substituted object aside preserves its bytes and
                    # inode without unlinking foreign/prior evidence. Uniqueness
                    # is exclusive: an existing quarantine blocks restoration.
                    replacement = f"{path.name}.recovery-{os.getpid()}-{uuid.uuid4().hex}.foreign"
                    os.mkdir(replacement, 0o700, dir_fd=bucket_fd)
                    quarantine_fd = os.open(
                        replacement, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                        dir_fd=bucket_fd,
                    )
                    descriptors.append(quarantine_fd)
                    _private_identity(quarantine_fd, root_dev)
                    _rename_noreplace(path.name, "foreign", src_dir_fd=bucket_fd, dst_dir_fd=quarantine_fd)
                require_absent_for_recovery(path.name)
                os.link(source_name, path.name, src_dir_fd=bucket_fd, dst_dir_fd=bucket_fd, follow_symlinks=True)
                verify_current_attempt()
            raise _RecoveryPersistenceError("canonical_attempt_preserved") from sync_error
        validate_namespace()
    finally:
        if temp_fd >= 0:
            os.close(temp_fd)
        if target_fd >= 0:
            os.close(target_fd)
        if bucket_fd >= 0:
            os.close(bucket_fd)
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def _assert_private_receipt(anchor: Path) -> None:
    """Require the existing private allocation anchor without reading its bytes."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(anchor, flags)
        try:
            info = os.fstat(descriptor)
        finally:
            os.close(descriptor)
    except OSError:
        raise ValueError("provider_transport_failure:receipt_anchor") from None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError("provider_transport_failure:receipt_anchor")


def _observation_error(
    failure: ModelUnavailable, observation_error: str,
    recovery_state: str = "unknown_state_reconcile_required",
) -> NoReturn:
    raise TransportFailureObservationError(failure, observation_error, recovery_state) from None


def record_transport_failure(
    *,
    budget: ProviderCallBudget,
    failure: ModelUnavailable,
    attempt_ordinal: object,
    response_observed: object,
) -> None:
    """Exclusively persist one bounded attempt record, or raise a typed error.

    ``receipt_path=None`` and pre-transport allocation denial are exact no-ops.
    No allocation counter is changed and no receipt bytes are read or written.
    """
    if not isinstance(failure, ModelUnavailable):
        raise TypeError("provider_transport_failure:type")
    if isinstance(failure, ProviderCallLimit) or budget._receipt_path is None:
        return
    try:
        record = _record(failure, budget.receipt(), attempt_ordinal, response_observed)
        payload = json.dumps(record, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")
        if len(payload) > MAX_RECORD_BYTES:
            raise ValueError("provider_transport_failure:record_too_large")
        # One fixed ordinal per trusted receipt lives outside allocation receipt
        # enumeration and outside other receipts' collision namespace.
        anchor = budget._receipt_path
        if not isinstance(anchor, Path) or not anchor.is_absolute():
            raise ValueError("provider_transport_failure:anchor")
        path = _record_path(anchor, attempt_ordinal)
    except Exception:
        _observation_error(failure, "projection_failed")
    try:
        _assert_private_receipt(anchor)
        expected_namespace = _prepare_private_evidence_parent(path)
        _publish_private_exclusive(path, payload, expected_namespace=expected_namespace)
    except ConflictError:
        _observation_error(failure, "collision")
    except _RecoveryPersistenceError as exc:
        _observation_error(failure, "write_failed", exc.recovery_state)
    except Exception:
        _observation_error(failure, "write_failed")
