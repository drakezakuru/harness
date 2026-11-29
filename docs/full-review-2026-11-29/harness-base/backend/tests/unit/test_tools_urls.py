"""Адреса из результатов поиска не несут секретов агенту: userinfo и параметры вроде access_token вырезаются."""

import pytest

from swarmdeck.services.tools import _without_userinfo


@pytest.mark.parametrize(("url", "expected"), [
    ("https://user:pw@example.com/a?x=1", "https://example.com/a?x=1"),
    ("https://example.com/p?access_token=abc123&page=2", "https://example.com/p?page=2"),
    ("https://example.com/p?page=2&API_KEY=zzz&refresh_token=q", "https://example.com/p?page=2"),
    ("https://example.com/p?token=abc", "https://example.com/p"),
    ("https://example.com/docs?author=me&sort=new", "https://example.com/docs?author=me&sort=new"),
    ("https://example.com/plain", "https://example.com/plain"),
])
def test_secrets_are_removed_from_result_urls(url, expected):
    assert _without_userinfo(url) == expected
