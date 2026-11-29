import pytest

from swarmdeck.services.owner_settings import confirmation_required


@pytest.mark.parametrize(
    ("mode", "card_requirement", "expected"),
    [
        ("auto", "none", False),
        ("auto", "debit", True),
        ("auto", "unknown", True),
        ("confirm", "none", True),
    ],
)
def test_confirmation_required(mode, card_requirement, expected):
    assert confirmation_required(mode, card_requirement) is expected


def test_confirmation_required_rejects_unknown_mode():
    with pytest.raises(ValueError):
        confirmation_required("automatic", "none")
