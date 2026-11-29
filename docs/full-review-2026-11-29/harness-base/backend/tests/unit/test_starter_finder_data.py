import json
from pathlib import Path

from swarmdeck.services import official_domains
from swarmdeck.services.profiles import _validate

DATA = json.loads((Path(__file__).resolve().parents[3] / "deploy" / "starter" / "finder-starter.json").read_text(encoding="utf-8"))


def test_starter_domains_are_valid_unique_and_exclude_shared_hosting():
    domains = DATA["official_domains"]
    assert len(domains) == len(set(domains)) <= official_domains.MAX_DOMAINS
    assert all(official_domains.normalize(d) == d for d in domains)
    assert not any(d.removeprefix("*.") in {"github.io", "vercel.app", "netlify.app", "pages.dev"} for d in domains)


def test_starter_profile_is_valid_and_created_disabled():
    profile = DATA["profile"]
    parsed = _validate(profile)
    assert parsed.enabled is False and parsed.filters.only_no_card is True and parsed.source_refs == []
