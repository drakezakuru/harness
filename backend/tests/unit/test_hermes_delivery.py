"""L9-HERMES-DELIVERY: чистые правила обязательства доставки — backoff, флуд-контроль, маркер дубля."""

import pytest

from swarmdeck.services import hermes_delivery
from swarmdeck.wire.errors import ErrorCode, SwarmError


def test_states_cover_the_obligation_lifecycle():
    assert set(hermes_delivery.STATES) == {"pending", "attempting", "delivered", "failed"}
    assert hermes_delivery.MAX_ATTEMPTS >= 2  # повтор существует, но ограничен


def test_backoff_grows_and_is_capped():
    steps = [hermes_delivery.backoff_seconds(n) for n in range(1, 9)]
    assert steps == sorted(steps)
    assert steps[0] >= 1  # флуд-контроль: мгновенного повтора нет
    assert steps[-1] == steps[-2] == hermes_delivery.BACKOFF_SECONDS[-1]


def test_telegram_retry_after_wins_when_larger():
    assert hermes_delivery.backoff_seconds(1, retry_after_seconds=120) == 120
    assert hermes_delivery.backoff_seconds(1, retry_after_seconds=120.1) == 121
    assert hermes_delivery.backoff_seconds(1, retry_after_seconds=1) == hermes_delivery.BACKOFF_SECONDS[0]
    assert hermes_delivery.backoff_seconds(1, retry_after_seconds=0) == hermes_delivery.BACKOFF_SECONDS[0]


@pytest.mark.parametrize("attempt_no", [0, -1, True, "1", 1.5])
def test_bad_attempt_no_is_rejected(attempt_no):
    with pytest.raises(SwarmError) as exc:
        hermes_delivery.backoff_seconds(attempt_no)
    assert exc.value.code is ErrorCode.validation_error


@pytest.mark.parametrize("retry_after", [-1, True, "30", float("nan"), float("inf"), 2**31])
def test_bad_retry_after_is_rejected(retry_after):
    with pytest.raises(SwarmError) as exc:
        hermes_delivery.backoff_seconds(1, retry_after_seconds=retry_after)
    assert exc.value.code is ErrorCode.validation_error
