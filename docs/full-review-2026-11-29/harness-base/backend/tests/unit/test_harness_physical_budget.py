from types import SimpleNamespace

import pytest

from swarmdeck.services.harness_runtime import (
    InvalidLaunch,
    physical_limits,
    require_supported_tree_budget,
)


@pytest.mark.parametrize("raw", [None, [], {"tokens": True}, {"cycles": 1.5},
                                 {"seconds": float("nan")}, {"seconds": 10**400}, {"usd": 1}])
def test_invalid_physical_budget_refused(raw):
    with pytest.raises(InvalidLaunch, match="invalid physical budget"):
        physical_limits({"limits": raw})


def test_physical_budget_and_unavailable_shared_tree():
    context = {"limits": {"tokens": 20, "seconds": 1.5, "cycles": 2}}
    limits = physical_limits(context)
    assert (limits.tokens, limits.seconds, limits.cycles) == (20, 1.5, 2)
    unlimited = SimpleNamespace(params={"harness_v1": {}})
    bounded = SimpleNamespace(params={"harness_v1": context})
    require_supported_tree_budget(unlimited)
    for tree in [(bounded, unlimited), (unlimited, bounded)]:
        with pytest.raises(InvalidLaunch, match="physical_tree_budget_unavailable"):
            require_supported_tree_budget(*tree)
