"""P022: distinct measured costs leave owner headroom without blocking a local read."""

import math
import time
from dataclasses import replace

import pytest

from sqwidix.resource_passport import (
    RESOURCE_COSTS,
    ResourceCost,
    action_resource_cost,
    measure_resources,
    verification_resource_cost,
)


@pytest.fixture
def healthy(tmp_path):
    workspace = tmp_path / "work"
    workspace.mkdir()
    return replace(measure_resources(workspace), observed_at=time.time(), cpu_count=8, load1=0.0,
                   ram_total_bytes=8192 * 1024 * 1024, ram_available_bytes=4096 * 1024 * 1024)


@pytest.mark.parametrize("ram_mb,profile,expected", [
    (16, "read", None),
    (768, "verification", None),
    (768, "browser", "resource_ram_headroom"),
    (1024, "build", "resource_ram_headroom"),
    (1536, "build", None),
])
def test_different_workloads_use_measured_capacity_above_the_owner_reserve(healthy, ram_mb, profile, expected):
    observation = replace(healthy, ram_available_bytes=ram_mb * 1024 * 1024)
    assert observation.headroom_blocker(RESOURCE_COSTS[profile], observation.observed_at) == expected


@pytest.mark.parametrize("field,value", [
    ("ram_available_bytes", None), ("ram_available_bytes", True), ("ram_available_bytes", -1),
    ("cpu_count", 0), ("cpu_count", True), ("load1", math.nan), ("load1", math.inf), ("load1", -1),
])
def test_unknown_or_invalid_measurement_never_admits_an_expensive_step(healthy, field, value):
    observation = replace(healthy, **{field: value})
    assert observation.headroom_blocker(RESOURCE_COSTS["browser"], healthy.observed_at) == "resource_measurement_unavailable"


def test_stale_capacity_and_exhausted_temp_quota_do_not_admit_an_expensive_step(healthy):
    assert healthy.headroom_blocker(RESOURCE_COSTS["browser"], healthy.observed_at + 16) == "resource_observation_stale"
    assert replace(healthy, temp_write_status="EDQUOT").headroom_blocker(RESOURCE_COSTS["build"], healthy.observed_at) == "temporary_quota_exceeded"


def test_heavy_selection_is_host_metadata_and_no_shell_action_is_added():
    assert action_resource_cost("read").profile == "read"
    assert action_resource_cost("browser_open").profile == "browser"
    assert action_resource_cost("spawn", {"target": "local"}).profile == "child"
    assert action_resource_cost("spawn", {"target": "cloud"}).profile == "read"
    assert action_resource_cost("mcp_call").profile == "process"
    assert verification_resource_cost(("/usr/bin/cargo", "test")).profile == "build"
    assert verification_resource_cost(("/usr/bin/pnpm", "run", "build")).profile == "build"
    assert verification_resource_cost(("/usr/bin/python3", "-I", "-c", "pass")).profile == "verification"
    from sqwidix.actions import ACTIONS
    assert "shell" not in ACTIONS and "run_command" not in ACTIONS


@pytest.mark.parametrize("ram,cpu", [(-1, 250), (True, 250), (256, -1), (256, math.inf)])
def test_invalid_host_cost_is_rejected_before_it_can_subtract_from_a_reserve(ram, cpu):
    with pytest.raises(ValueError):
        ResourceCost("fixture", ram, cpu)


@pytest.mark.parametrize("reserve", [-1, True, math.nan, math.inf, "512"])
def test_invalid_owner_reserve_cannot_approve_a_heavy_step(healthy, reserve):
    with pytest.raises(ValueError):
        healthy.headroom_blocker(RESOURCE_COSTS["build"], healthy.observed_at, owner_reserve_mb=reserve)
