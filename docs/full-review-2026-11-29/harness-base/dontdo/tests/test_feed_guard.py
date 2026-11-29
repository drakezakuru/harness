import pytest

from dontdo.guards.base import GuardViolation
from dontdo.guards.feed import assert_cursor_available, assert_scan_cursor


def test_cursor_at_watermark_is_available_but_older_is_rejected():
    assert_cursor_available(10, 10)
    with pytest.raises(GuardViolation) as caught:
        assert_cursor_available(9, 10)
    assert caught.value.rule == "B23"
    assert caught.value.code == "cursor_expired"


def test_expired_cursor_is_rejected_even_when_history_is_retained():
    with pytest.raises(GuardViolation) as caught:
        assert_cursor_available(10, 0, expired=True)
    assert caught.value.code == "cursor_expired"


def test_scan_cursor_cannot_skip_unchecked_sequences():
    assert_scan_cursor(8, 8)
    with pytest.raises(GuardViolation) as caught:
        assert_scan_cursor(7, 8)
    assert caught.value.rule == "B23"
    assert caught.value.code == "validation_error"
