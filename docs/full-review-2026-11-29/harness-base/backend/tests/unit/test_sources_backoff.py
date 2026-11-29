import uuid
from datetime import timedelta

import pytest

from swarmdeck.services.sources import transient_backoff


def test_transient_backoff_is_capped_exponential_with_deterministic_jitter():
    low = uuid.UUID(int=0)  # jitter 0.85
    assert transient_backoff(1, low) == timedelta(seconds=25.5)
    assert transient_backoff(2, low) == timedelta(seconds=51)
    assert transient_backoff(32, low) == timedelta(seconds=600)
    high = uuid.UUID(int=30)  # jitter 1.15
    assert transient_backoff(1, high) == timedelta(seconds=34.5)
    assert transient_backoff(32, high) == timedelta(seconds=600)


def test_transient_backoff_rejects_invalid_failure_count():
    with pytest.raises(ValueError):
        transient_backoff(0, uuid.UUID(int=0))
