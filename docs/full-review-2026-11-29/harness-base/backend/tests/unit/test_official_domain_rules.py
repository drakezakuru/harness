"""Список официальных доменов: нормализация и покрытие хостов без БД."""

import pytest

from swarmdeck.services.official_domains import candidates, normalize
from swarmdeck.wire.errors import SwarmError


def test_normalize_accepts_plain_and_wildcard_domains_only():
    assert normalize("  Example.COM. ") == "example.com" and normalize("*.docs.example.com") == "*.docs.example.com"
    for bad in ("", "example", "https://example.com", "example.com/path", "example.com:443", "127.0.0.1", "*.10.0.0.1", "a b.com", "-a.com", None, 5, "x" * 300 + ".com"):
        with pytest.raises(SwarmError):
            normalize(bad)


def test_a_host_is_covered_by_itself_www_and_explicit_wildcards_only():
    assert set(candidates("www.Example.com")) >= {"www.example.com", "example.com"}
    assert "example.com" in candidates("example.com") and "*.example.com" not in candidates("example.com")
    sub = set(candidates("docs.eu.example.com"))
    assert {"docs.eu.example.com", "*.eu.example.com", "*.example.com"} <= sub and "example.com" not in sub and "*.com" not in sub


def test_unicode_hosts_are_compared_in_punycode():
    assert normalize("Пример.рф") == "xn--e1afmkfd.xn--p1ai" and normalize("*.пример.рф") == "*.xn--e1afmkfd.xn--p1ai"
    assert "xn--e1afmkfd.xn--p1ai" in candidates("пример.рф")
