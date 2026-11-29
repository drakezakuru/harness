"""C12: ResourceLease. Байты канонические; CPU — миллиядра (1000 = 1 vCPU)."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, StrictStr

from swarmdeck.wire.types import ID, Count, Revision, Time

MIB = 1024 * 1024


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ResourceKind(StrEnum):
    executor = "executor"
    browser_process = "browser_process"
    browser_context = "browser_context"
    display_vnc = "display_vnc"
    service_job = "service_job"


class ResourceLeaseState(StrEnum):
    reserved = "reserved"
    active = "active"
    releasing = "releasing"
    released = "released"
    orphaned = "orphaned"


# занимают ресурс: освобождённый — единственное состояние, которое не считается
OCCUPYING_STATES = (
    ResourceLeaseState.reserved,
    ResourceLeaseState.active,
    ResourceLeaseState.releasing,
    ResourceLeaseState.orphaned,
)


class ResourceRequest(_Strict):
    ram_bytes: Count
    cpu_millicores: Count
    pids: Count
    disk_bytes: Count
    inodes: Count


class ResourceLease(_Strict):
    resource_lease_id: ID
    revision: Revision
    task_id: ID | None
    run_id: ID | None
    kind: ResourceKind
    profile_revision: Revision
    state: ResourceLeaseState
    ram_bytes: Count
    cpu_millicores: Count
    pids: Count
    disk_bytes: Count
    inodes: Count
    shared_base_ref: ID | None
    physical_ref: StrictStr | None
    expires_at: Time
    measured_at: Time | None

    def public_view(self) -> ResourceLease:
        """Для владельца: физическая ссылка внутренняя, наружу идут только объёмы и состояние."""
        return self.model_copy(update={"physical_ref": None})


class ResourceTotals(_Strict):
    ram_bytes: Count
    cpu_millicores: Count
    pids: Count
    disk_bytes: Count
    inodes: Count


class ResourceUsage(_Strict):
    """Потолки профиля, занятое живыми lease'ами и остаток (по плану, без учёта измеренных метрик)."""

    profile_revision: Revision
    configured: bool
    caps: ResourceTotals
    committed: ResourceTotals
    available: ResourceTotals
