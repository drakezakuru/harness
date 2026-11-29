"""Реферальный адрес распознаётся по самому адресу; страницы программ без личного кода — нет."""

import pytest

from swarmdeck.services.findings import looks_referral


@pytest.mark.parametrize(
    "url",
    [
        "https://acme.example/signup?ref=friend42",
        "https://acme.example/?utm_source=x&REFERRAL_CODE=abc",
        "https://acme.example/join?invite=Zx91",
        "https://acme.example/x?aff_id=77",
        "https://acme.example/invite/AbC123",
        "https://acme.example/ref/friend_42/",
        "https://acme.example/referral/code-9z",
    ],
)
def test_personal_codes_in_the_address_are_referral(url):
    assert looks_referral(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "https://acme.example/",
        "https://acme.example/signup?utm_source=newsletter",
        "https://acme.example/signup?ref=",
        "https://acme.example/referral",
        "https://acme.example/referral/terms",
        "https://acme.example/referral-program",
        "https://acme.example/blog/invite-your-team",
        "https://acme.example/invite",
        "not a url at all",
        "http://[::1",
    ],
)
def test_programme_pages_and_empty_codes_are_not(url):
    assert looks_referral(url) is False
