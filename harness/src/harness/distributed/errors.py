"""Fail-closed errors for the distributed orchestration layer.

Messages are short machine-readable codes or bounded ASCII; they never echo
untrusted identifiers or file contents, mirroring the harness convention.
"""

from __future__ import annotations


class DistError(Exception):
    """Base class for every distributed-orchestration failure."""


class ValidationError(DistError, ValueError):
    """Rejected value: bad shape, range or identifier. The message is a stable code."""


class RegistryError(DistError):
    """Node registry misuse (unknown node, stale observation requested live)."""


class StoreError(DistError):
    """Durable store failure (missing row, corrupt state, closed handle)."""


class DuplicateTaskError(StoreError):
    """A task id was submitted again with a different spec (no silent overwrite)."""


class LeaseError(DistError):
    """Lease rejected: already held, stale fence epoch, inactive or expired."""


class PoolError(DistError):
    """Worker pool misuse (unknown worker, impossible target)."""


class PlanError(DistError, ValueError):
    """Invalid placement configuration (bad sorting window, negative capacity)."""
