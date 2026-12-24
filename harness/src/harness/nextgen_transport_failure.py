"""Exclusive, sanitized diagnostics for one allocated transport failure.

A completed HTTP exchange is not a validated model answer.  This module never
records request/response payloads, exception text, paths, headers or provider
identities, and it never authorizes another attempt.  The trusted allocation
receipt path is only a parent-directory anchor; the receipt itself is not read
or modified here.
"""
from __future__ import annotations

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
from .atomic_write import ConflictError, atomic_write_bytes, _open_dir_chain, _write_all_fd
from .model import GenerationProbe, ModelUnavailable, ProviderCallBudget, ProviderCallLimit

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

    def __init__(self, failure: ModelUnavailable, observation_error: str) -> None:
        if observation_error not in _OBSERVATION_ERRORS:
            observation_error = "projection_failed"
        self.code = "provider_transport_failure_observation"
        self.observation_error = observation_error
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


def _discard_owned_link(directory: int, name: str, identity: tuple[int, int]) -> None:
    """Remove only this invocation's just-created inode, never prior evidence."""
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == identity:
            os.unlink(name, dir_fd=directory)
            os.fsync(directory)
    except OSError:
        # Preserve the original typed persistence failure. A different inode or
        # concurrent replacement is deliberately left untouched.
        pass


def _publish_private_exclusive(
    path: Path, payload: bytes,
    expected_namespace: tuple[tuple[Path, tuple[int, int]], ...] | None = None,
) -> None:
    """Publish through a validated parent descriptor, never a stale pathname."""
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
    temp_created = False
    published = False
    success = False
    temp_identity: tuple[int, int] | None = None
    temp_name = f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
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
            # Re-resolve the anchor and both descriptor-backed dirs. Comparison
            # includes dev+inode, UID, and exact private mode at each checkpoint.
            _verify_private_path(base, base_identity)
            _verify_private_path(root, root_identity)
            _verify_private_path(bucket, bucket_identity)
            _private_identity(bucket_fd, root_dev, bucket_identity)

        validate_namespace()
        temp_fd = os.open(
            temp_name,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=bucket_fd,
        )
        temp_created = True
        _write_all_fd(temp_fd, payload)
        os.fchmod(temp_fd, 0o600)
        info = os.fstat(temp_fd)
        temp_identity = (info.st_dev, info.st_ino)
        os.fsync(temp_fd)
        os.close(temp_fd)
        temp_fd = -1

        validate_namespace()
        try:
            os.link(temp_name, path.name, src_dir_fd=bucket_fd, dst_dir_fd=bucket_fd, follow_symlinks=False)
        except FileExistsError:
            # Preserve legacy distinction: an ordinary prior record collides;
            # symlinks, directories, links, and other unsafe nodes write-fail.
            existing = os.stat(path.name, dir_fd=bucket_fd, follow_symlinks=False)
            if stat.S_ISREG(existing.st_mode) and existing.st_nlink == 1:
                raise ConflictError("provider_transport_failure:record_collision") from None
            raise
        published = True
        validate_namespace()
        os.unlink(temp_name, dir_fd=bucket_fd)
        temp_created = False
        os.fsync(bucket_fd)
        validate_namespace()
        success = True
    finally:
        if temp_fd >= 0:
            os.close(temp_fd)
        if not success:
            # Cleanup is restricted to the still-pinned private descriptor and
            # exact inode created above, including after a path replacement.
            if temp_identity is not None:
                if published:
                    _discard_owned_link(bucket_fd, path.name, temp_identity)
                if temp_created:
                    _discard_owned_link(bucket_fd, temp_name, temp_identity)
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


def _observation_error(failure: ModelUnavailable, observation_error: str) -> NoReturn:
    raise TransportFailureObservationError(failure, observation_error) from None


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
    except Exception:
        _observation_error(failure, "write_failed")
