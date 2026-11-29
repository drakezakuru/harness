"""Форум lolz: с 2026-10-15 (C16 снят) разрешены любые разделы и хосты маркета."""

import pytest

from dontdo.guards.lolz import ALLOWED_FORUMS, validate_forum, validate_url


@pytest.mark.parametrize("forum_id", [9, 897, 21, 766, 848, 1064, 1, 99999])
def test_any_forum_passes(forum_id: int) -> None:
    validate_forum(forum_id)


def test_default_collection_forums_cover_freebies_and_giveaways() -> None:
    # разделы по умолчанию — стартовый набор сбора, а не ограничение
    assert {9, 897} <= set(ALLOWED_FORUMS)
    assert {21, 766, 848} <= set(ALLOWED_FORUMS)


@pytest.mark.parametrize("url", [
    "https://api.lolz.team/threads?forum_id=9",
    "https://api.lolz.team/threads?forum_id=848",
    "https://lzt.market/accounts",
    "https://lzt-market.readme.io/reference/market",
    "https://market.lolz.live/",
])
def test_any_forum_or_market_url_passes(url: str) -> None:
    validate_url(url)
