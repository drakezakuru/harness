"""Нормализация service_id: один сервис — один идентификатор."""

from __future__ import annotations

import pytest

from swarmdeck.services import service_id as sid


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("oumi", "oumi"),
        ("oumi-ai", "oumi"),
        ("oumi-platform", "oumi"),
        ("Oumi", "oumi"),
        ("  oumi  ", "oumi"),
        ("https://oumi.ai/pricing", "oumi"),
        ("https://www.hetzner.com/cloud", "hetzner"),
        ("hetzner-cloud", "hetzner"),
        ("agentrouter.org", "agentrouter"),
        ("openrouter", "openrouter"),
        ("google-ai-studio", "google-ai-studio"),
        ("digitalocean", "digitalocean"),
        ("mistral-ai", "mistral"),
    ],
)
def test_normalizes_to_one_form(raw, expected):
    assert sid.normalize_service_id(raw) == expected


def test_oumi_variants_collapse_to_one():
    """Реальный случай: четыре находки про oumi с тремя разными id."""
    variants = ["oumi", "oumi-ai", "oumi-platform"]
    normalized = {sid.normalize_service_id(v) for v in variants}
    assert normalized == {"oumi"}


def test_url_and_slug_are_the_same_service():
    assert sid.same_service("https://oumi.ai/pricing", "oumi-platform")
    assert sid.same_service("hetzner-cloud", "https://www.hetzner.com/cloud")


def test_different_services_are_not_merged():
    """Нельзя схлопывать разные сервисы только потому, что похожи."""
    assert not sid.same_service("openrouter", "opencode")
    assert not sid.same_service("groq", "groq-cloud-free")
    assert not sid.same_service("type-com", "typeform")


def test_empty_and_garbage_are_rejected():
    assert sid.normalize_service_id(None) is None
    assert sid.normalize_service_id("") is None
    assert sid.normalize_service_id("   ") is None
    assert sid.normalize_service_id("!!!") is None


def test_qualifier_is_stripped_only_once():
    """`oumi-platform-ai` → `oumi`, а не `oumi-platform`."""
    assert sid.normalize_service_id("oumi-platform-ai") == "oumi"


def test_short_leftover_is_not_stripped():
    """`ai` слева — не имя сервиса, срезать нельзя."""
    assert sid.normalize_service_id("ai-platform") == "ai-platform"


def test_pick_canonical_chooses_shortest():
    assert sid.pick_canonical(["oumi-platform", "oumi-ai", "oumi"]) == "oumi"
    assert sid.pick_canonical(["oumi-platform", "oumi-ai"]) == "oumi"


def test_pick_canonical_is_stable():
    """Один и тот же набор в разном порядке — один результат."""
    assert sid.pick_canonical(["b-service", "a-service"]) == sid.pick_canonical(
        ["a-service", "b-service"]
    )


def test_pick_canonical_handles_empty():
    assert sid.pick_canonical([]) is None
    assert sid.pick_canonical(["", "  "]) is None
