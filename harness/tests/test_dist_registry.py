"""Node registry: heartbeat RAM/CPU/load/roles/zones and explicit staleness."""

from __future__ import annotations

from pathlib import Path

import pytest

from dist_testkit import obs
from sqwidix.distributed.errors import RegistryError
from sqwidix.distributed.model import NodeObservation
from sqwidix.distributed.registry import NodeRegistry, measure_linux_node


def test_heartbeat_stores_measured_facts_and_is_readable():
    registry = NodeRegistry(ttl_s=10)
    observation = obs("node-a", now=100.0, ram_free_mb=2048, load1=1.5, roles=frozenset({"coder"}))
    assert registry.heartbeat(observation) is True
    assert registry.get("node-a") == observation
    assert len(registry) == 1


def test_heartbeat_rejects_non_observation():
    registry = NodeRegistry()
    with pytest.raises(RegistryError):
        registry.heartbeat({"node_id": "node-a"})  # type: ignore[arg-type]


def test_freshness_uses_ttl_and_stale_is_not_capacity():
    registry = NodeRegistry(ttl_s=10)
    registry.heartbeat(obs("node-a", now=100.0))
    assert registry.fresh("node-a", now=110.0) is not None
    assert registry.fresh("node-a", now=110.1) is None
    assert registry.is_stale("node-a", now=200.0) is True
    assert registry.is_stale("unknown", now=100.0) is True


def test_out_of_order_heartbeat_does_not_overwrite_fresher_facts():
    registry = NodeRegistry(ttl_s=100)
    newer = obs("node-a", now=200.0, ram_free_mb=999)
    older = obs("node-a", now=100.0, ram_free_mb=1)
    assert registry.heartbeat(newer) is True
    assert registry.heartbeat(older) is False
    assert registry.get("node-a").ram_free_mb == 999


def test_same_timestamp_is_ignored_so_late_duplicate_cannot_regress():
    registry = NodeRegistry(ttl_s=100)
    first = obs("node-a", now=100.0, ram_free_mb=500)
    duplicate = obs("node-a", now=100.0, ram_free_mb=10)
    registry.heartbeat(first)
    assert registry.heartbeat(duplicate) is False
    assert registry.get("node-a").ram_free_mb == 500


def test_fresh_observations_filters_by_role_and_ttl():
    registry = NodeRegistry(ttl_s=10)
    registry.heartbeat(obs("coder-node", now=100.0, roles=frozenset({"coder"})))
    registry.heartbeat(obs("browser-node", now=100.0, roles=frozenset({"browser"})))
    registry.heartbeat(obs("dead", now=1.0, roles=frozenset({"coder"})))
    fresh = registry.fresh_observations(now=105.0, roles={"coder"})
    assert set(fresh) == {"coder-node"}


def test_remove_and_all():
    registry = NodeRegistry()
    registry.heartbeat(obs("node-a", now=1.0))
    registry.heartbeat(obs("node-b", now=1.0))
    assert {o.node_id for o in registry.all()} == {"node-a", "node-b"}
    assert registry.remove("node-a") is True
    assert registry.remove("node-a") is False
    assert len(registry) == 1


def test_load_ratio_is_load_per_core():
    observation = obs("node-a", now=1.0, load1=4.0, cpu_count=4)
    assert observation.load_ratio == 1.0


def test_invalid_ttl_is_rejected():
    with pytest.raises(RegistryError):
        NodeRegistry(ttl_s=0)


def test_observation_rejects_impossible_ram():
    with pytest.raises(ValueError):
        NodeObservation(
            node_id="n", observed_at=1.0, cpu_count=2, load1=0.0,
            ram_total_mb=100, ram_free_mb=200, roles=frozenset({"coder"}), zone="z", max_agents=1,
        )


@pytest.mark.skipif(not Path("/proc/meminfo").is_file(), reason="Linux procfs required")
def test_linux_heartbeat_samples_real_host():
    registry = NodeRegistry()
    observation = measure_linux_node("n", roles=frozenset({"coder"}), zone="local", max_agents=2)
    assert observation.ram_total_mb > 0
    assert 0 <= observation.ram_free_mb <= observation.ram_total_mb
    assert observation.cpu_count > 0
    assert registry.heartbeat(observation)
    assert registry.fresh("n", now=observation.observed_at) == observation


def test_measurement_failure_does_not_publish_capacity(monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError("procfs unavailable")

    monkeypatch.setattr(Path, "read_text", unavailable)
    with pytest.raises(RegistryError, match="node:measurements_unavailable"):
        measure_linux_node("n", roles=frozenset({"coder"}), zone="local", max_agents=2)
