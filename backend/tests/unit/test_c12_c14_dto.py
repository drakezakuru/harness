"""C12/C14: строгие DTO ресурсов и готовности сети (без БД)."""

import pytest
from pydantic import ValidationError

from swarmdeck.wire.c12_resource import ResourceLease, ResourceRequest
from swarmdeck.wire.c14_readiness import FlowSpec, ReadinessReport

ID = "00000000-0000-4000-8000-000000000001"
DIGEST = "sha256:" + "a" * 64


def flow(**kw):
    values = {
        "flow_id": "api-postgres", "source_service": "api", "destination_ref": "postgres", "transport": "tcp",
        "port": 5432, "address_family": "ipv4", "purpose": "api → postgres", "decision": "allow",
    }
    values.update(kw)
    return values


def report(**kw):
    values = {
        "environment": "test", "boot_id": ID, "restore_epoch": "0", "network_generation": "1",
        "policy_digest": DIGEST, "docker_backend": "nftables", "resource_profile_revision": "2",
        "ipv4": "verified", "ipv6": "disabled_verified",
        "flow_results": [{"flow_id": "api-postgres", "result": "allow_verified", "evidence_id": ID}],
    }
    values.update(kw)
    return values


def test_a_valid_flow_spec_is_accepted_and_unix_flows_have_no_port():
    assert FlowSpec.model_validate(flow()).port == 5432
    unix = FlowSpec.model_validate(flow(transport="unix", port=None, address_family="unix"))
    assert unix.port is None


@pytest.mark.parametrize(
    "bad",
    [
        flow(port=0),
        flow(port=65536),
        flow(port=None),  # tcp без порта
        flow(transport="unix", port=5432, address_family="unix"),
        flow(transport="unix", port=None, address_family="ipv4"),
        flow(transport="tcp", address_family="unix"),
        flow(destination_ref="http://example.com/x"),  # сырой URL вместо ссылки из закрытой конфигурации
        flow(destination_ref="10.0.0.0/8"),  # широкая подсеть
        flow(flow_id="Bad Id"),
        flow(decision="maybe"),
        flow(extra="x"),
    ],
)
def test_flow_specs_with_urls_subnets_or_broken_ports_are_rejected(bad):
    with pytest.raises(ValidationError):
        FlowSpec.model_validate(bad)


def test_a_report_cannot_carry_state_or_times_the_service_assigns():
    assert ReadinessReport.model_validate(report()).ipv4.value == "verified"
    for extra in ({"state": "ready"}, {"verified_at": "2026-10-09T00:00:00.000000Z"}, {"expires_at": "x"}):
        with pytest.raises(ValidationError):
            ReadinessReport.model_validate(report(**extra))


def test_a_report_rejects_duplicate_flows_unknown_results_and_loose_epochs():
    duplicate = report(flow_results=report()["flow_results"] * 2)
    with pytest.raises(ValidationError):
        ReadinessReport.model_validate(duplicate)
    for bad in (
        report(ipv4="maybe"), report(ipv6="skipped"), report(docker_backend="pf"),
        report(network_generation=1), report(network_generation="01"), report(policy_digest="abc"),
        report(boot_id="not-a-uuid"),
    ):
        with pytest.raises(ValidationError):
            ReadinessReport.model_validate(bad)


def lease(**kw):
    values = {
        "resource_lease_id": ID, "revision": "1", "task_id": None, "run_id": None, "kind": "executor",
        "profile_revision": "1", "state": "active", "ram_bytes": 1, "cpu_millicores": 1, "pids": 1,
        "disk_bytes": 1, "inodes": 1, "shared_base_ref": None, "physical_ref": "container-1",
        "expires_at": "2026-10-09T00:00:00.000000Z", "measured_at": None,
    }
    values.update(kw)
    return values


def test_the_owner_view_of_a_lease_never_carries_the_physical_reference():
    full = ResourceLease.model_validate(lease())
    assert full.physical_ref == "container-1" and full.public_view().physical_ref is None


@pytest.mark.parametrize("bad", [lease(kind="gpu"), lease(state="stuck"), lease(ram_bytes=-1), lease(ram_bytes=1.5)])
def test_lease_enums_and_amounts_are_closed(bad):
    with pytest.raises(ValidationError):
        ResourceLease.model_validate(bad)


def test_a_resource_request_takes_whole_non_negative_amounts_only():
    ResourceRequest(ram_bytes=1, cpu_millicores=0, pids=0, disk_bytes=0, inodes=0)
    with pytest.raises(ValidationError):
        ResourceRequest(ram_bytes=-1, cpu_millicores=0, pids=0, disk_bytes=0, inodes=0)
    with pytest.raises(ValidationError):
        ResourceRequest(ram_bytes=1, cpu_millicores=0, pids=0, disk_bytes=0)
