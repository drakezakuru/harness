"""Public unified-feed serialization uses synthetic secret-shaped canaries only."""

import json

import pytest

from dontdo.guards.secrets import REDACTED
from swarmdeck.services.findings_feed import FeedEntry


def entry(**changes):
    values = dict(
        kind="feed", entry_id="synthetic-id", title="Public title", url="https://example.com/post",
        body="Public body", published_at=None, platform="rss",
    )
    return FeedEntry(**(values | changes))


@pytest.mark.parametrize("field", [
    "entry_id", "title", "body", "platform", "amount", "status", "verdict", "source_name",
])
def test_all_public_strings_are_redacted(field):
    canary = "sk-" + "Q" * 30
    payload = entry(**{field: canary}).as_dict()
    assert canary not in json.dumps(payload)
    assert payload["id" if field == "entry_id" else field] == REDACTED


def test_nested_metadata_and_sensitive_keys_are_redacted_without_mutation():
    canary = "ghp_" + "Q" * 32
    extra = {"nested": [canary, {"label": canary, "password": "short-sensitive-value"}],
             canary: "label", "importance": 2, "missing": None, "enabled": True}
    payload = entry(extra=extra).as_dict()
    assert canary not in json.dumps(payload)
    assert "short-sensitive-value" not in json.dumps(payload)
    assert payload["extra"]["nested"] == [REDACTED, {"label": REDACTED, "password": REDACTED}]
    assert payload["extra"]["importance"] == 2
    assert payload["extra"]["enabled"] is True
    assert payload["extra"]["missing"] is None
    assert extra["nested"][0] == canary


@pytest.mark.parametrize("encoding", ["raw", "percent", "base64"])
def test_secret_bearing_urls_are_not_returned_as_links(encoding):
    import base64

    canary = "sk-" + "Q" * 30
    encoded = canary
    if encoding == "percent":
        encoded = "".join(f"%{ord(char):02x}" for char in canary)
    elif encoding == "base64":
        encoded = base64.b64encode(canary.encode()).decode()
    payload = entry(url="https://example.com/?token=" + encoded).as_dict()
    assert payload["url"] is None
    assert canary not in json.dumps(payload)
    assert entry().as_dict()["url"] == "https://example.com/post"


@pytest.mark.parametrize("title_limit", [120, 200])
def test_clipping_is_explicit_and_happens_only_after_redaction(title_limit):
    canary = "sk-" + "Q" * 30
    payload = entry(title="x " * (title_limit // 2 - 2) + canary,
                    body="x " * 298 + canary, title_limit=title_limit).as_dict()
    assert "sk-" not in payload["title"]
    assert "sk-" not in payload["body"]
    assert payload["title_truncated"] is True
    assert payload["body_truncated"] is True
    assert len(payload["title"]) <= title_limit
    assert len(payload["body"]) == 600


def test_exact_boundaries_and_short_payload_are_not_marked_truncated():
    payload = entry(title="t" * 200, body="b" * 600).as_dict()
    assert payload["title_truncated"] is False
    assert payload["body_truncated"] is False
    assert len(payload["title"]) == 200
    assert len(payload["body"]) == 600
    assert entry().as_dict()["title"] == "Public title"


def test_legacy_metadata_is_explicitly_unknown_not_derived_from_text():
    payload = entry(source_name="same label").as_dict()
    assert payload["source_kind"] == "unknown"
    assert payload["source_id"] is None
    assert payload["source_identity_status"] == "unavailable"
    assert payload["timestamp_basis"] == "unknown"
    assert entry(timestamp_basis="event").as_dict()["timestamp_basis"] == "unknown"


def test_origin_uuid_is_stable_and_independent_of_redacted_display_name():
    import uuid
    from datetime import UTC, datetime

    origin = uuid.UUID(int=42)
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    for label in ["old name", "new name", "sk-" + "Q" * 30]:
        payload = entry(source_kind="info_feed", source_id=origin, source_name=label,
                        published_at=stamp, timestamp_basis="event").as_dict()
        assert payload["source_id"] == str(origin)
        assert payload["source_identity_status"] == "known"
        assert payload["timestamp_basis"] == "event"
        assert payload["published_at"] == stamp.isoformat()
