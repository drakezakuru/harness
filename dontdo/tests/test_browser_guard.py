from __future__ import annotations

import pytest

from dontdo.guards import browser
from dontdo.guards.base import GuardViolation


class Resolver:
    def __init__(self, addresses: list[str]):
        self.addresses = addresses

    async def resolve(self, host: str) -> list[str]:
        return self.addresses


@pytest.mark.parametrize("url", ["file:///etc/passwd", "chrome://settings", "about:blank", "data:text/plain,x", "javascript:alert(1)", "ftp://example.com"])
async def test_non_http_urls_are_denied(url: str) -> None:
    with pytest.raises(GuardViolation):
        await browser.validate_url(url, Resolver(["93.184.216.34"]))


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://10.0.0.1/", "http://[::1]/", "http://metadata.google.internal/"])
async def test_internal_targets_are_denied(url: str) -> None:
    resolver = Resolver(["93.184.216.34"])
    if "metadata" in url:
        resolver = Resolver(["169.254.169.254"])
    with pytest.raises(GuardViolation):
        await browser.validate_url(url, resolver)


async def test_public_target_passes_and_any_interaction_is_allowed() -> None:
    target = await browser.validate_url("https://example.com/", Resolver(["93.184.216.34"]))
    assert target.host == "example.com"
    # с 2026-10-15 формы регистрации/входа/оплаты и неизвестная классификация разрешены
    browser.classify_interaction("click", form_kind="content")
    browser.classify_interaction("type", form_kind=None)
    browser.classify_interaction("click", form_kind="registration")
    browser.classify_interaction("type", form_kind="payment", input_type="password")


def test_secret_in_input_is_still_rejected() -> None:
    # гигиена секретов (B2) остаётся: свой ключ в поле страницы не вводится
    secret = "sk-" + "ab12" * 12
    with pytest.raises(GuardViolation) as error:
        browser.reject_sensitive_input(f"введи {secret}")
    assert error.value.rule == "B2"
    assert browser.reject_sensitive_input("обычный текст") is None
