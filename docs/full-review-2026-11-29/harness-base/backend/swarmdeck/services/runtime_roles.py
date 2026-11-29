"""Roles implemented by the ordinary loop; runtime eligibility is separate from capabilities."""

from __future__ import annotations

import hashlib
from collections.abc import Collection
from typing import Literal, get_args

from swarmdeck.services.capabilities import resolve_role

LoopRole = Literal["researcher", "finder", "reviewer", "recruiter", "designer", "finding-researcher"]
LOOP_ROLES: frozenset[str] = frozenset(get_args(LoopRole))
RUNTIME_ROLES_INFO = "runtime_supported_roles"

# Version 2 adds the run-fenced registry directive consumer in ServicePort.
# Version 1 workers cannot consume it; never relabel their persisted runs.
LOOP_ADAPTER_DIGEST = "sha256:" + hashlib.sha256(b"swarmdeck-loop-adapter-2").hexdigest()


def role_supported(role: str, supported_roles: Collection[str] | None) -> bool:
    """None means the runtime has not supplied an eligibility restriction."""
    return supported_roles is None or resolve_role(role) in supported_roles
