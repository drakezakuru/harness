"""P021: invalid or future resource clocks never advertise free capacity."""

import math

import pytest

from dist_testkit import obs
from sqwidix.distributed.errors import RegistryError
from sqwidix.distributed.registry import NodeRegistry


@pytest.mark.parametrize("now", [99.0, math.nan, math.inf, -math.inf, True, "105"])
def test_untrusted_reader_clock_never_turns_an_observation_into_capacity(now):
    registry = NodeRegistry(ttl_s=10)
    registry.observe(obs("local", now=100.0))
    assert registry.fresh("local", now=now) is None
    assert registry.is_stale("local", now=now) is True
    assert registry.fresh_observations(now=now) == {}


def test_positive_infinite_ttl_is_not_an_endless_capacity_lease():
    with pytest.raises(RegistryError, match="ttl_s:invalid"):
        NodeRegistry(ttl_s=math.inf)
