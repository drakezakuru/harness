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
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

from .atomic_write import ConflictError, atomic_write_bytes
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
    if not receipt_directory.name:
        raise ValueError("provider_transport_failure:anchor")
    root = receipt_directory.with_name(receipt_directory.name + ".transport-failures")
    # Distinct receipts have independent ordinals even when they share a review
    # parent. The bounded digest binds the record without copying private paths,
    # provider text, or IDs into this separate diagnostic namespace.
    allocation_digest = hashlib.sha256(os.fsencode(anchor.name)).hexdigest()[:24]
    return root / allocation_digest / f"attempt-{attempt_ordinal:04d}.json"


def _prepare_private_evidence_parent(path: Path) -> None:
    for directory in (path.parent.parent, path.parent):
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.stat(follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077 \
                or hasattr(os, "getuid") and info.st_uid != os.getuid():
            raise ValueError("provider_transport_failure:evidence_directory")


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
        _prepare_private_evidence_parent(path)
        atomic_write_bytes(path, payload, mode=0o600, expect_missing=True)
    except ConflictError:
        _observation_error(failure, "collision")
    except Exception:
        _observation_error(failure, "write_failed")
