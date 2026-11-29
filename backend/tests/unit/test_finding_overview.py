"""Обзор находок: сумма в долларах, фильтры и сводка по источникам."""

from __future__ import annotations

import uuid

from swarmdeck.services import finding_overview


def _item(**kwargs) -> finding_overview.FindingOverview:
    base = dict(
        finding_id=str(uuid.uuid4()),
        service_name="Groq",
        service_id="groq",
        offer_kind="llm",
        offer_kind_label="API-ключ / LLM",
        status="new",
        verification_status="confirmed_terms",
        worth_score=7,
        effort_score=2,
        usd_total=None,
        amount_units=["usd"],
        card_requirement="none",
        claim_state="none",
        claim_label="не пробовали",
        claim_route="—",
        claim_task_id=None,
        attempt_note=None,
        source_host="console.groq.com",
        source_kinds=["primary"],
        profile_names=["Бесплатные LLM-кредиты"],
        evidence_count=2,
        canonical_url="https://console.groq.com/",
    )
    base.update(kwargs)
    return finding_overview.FindingOverview(**base)


def test_usd_total_only_usd_and_dollar_credits() -> None:
    assert finding_overview.usd_total([{"unit": "usd", "amount": "50"}]) == 50.0
    assert finding_overview.usd_total([{"unit": "credits", "unit_label": "$ credits", "amount": "20"}]) == 20.0
    assert finding_overview.usd_total([{"unit": "credits", "unit_label": "tokens", "amount": "20"}]) is None
    assert finding_overview.usd_total([{"unit": "tokens", "amount": "300000"}]) is None
    assert finding_overview.usd_total([]) is None


def test_usd_total_sums_usd_amounts() -> None:
    assert finding_overview.usd_total([{"unit": "usd", "amount": "25"}, {"unit": "usd", "amount": "50"}]) == 75.0


def test_filter_by_claim_bucket() -> None:
    taken = _item(claim_state="succeeded")
    failed = _item(claim_state="failed")
    untouched = _item(claim_state="none")
    assert finding_overview.matches(taken, claim_bucket="taken")
    assert not finding_overview.matches(failed, claim_bucket="taken")
    assert finding_overview.matches(failed, claim_bucket="failed")
    assert finding_overview.matches(untouched, claim_bucket="untouched")
    assert finding_overview.matches(_item(claim_state="unknown"), claim_bucket="failed")


def test_filter_by_kind_source_and_search() -> None:
    item = _item(usd_total=50.0)
    assert finding_overview.matches(item, offer_kinds=["llm"])
    assert not finding_overview.matches(item, offer_kinds=["proxy"])
    assert finding_overview.matches(item, source_host="console.groq.com")
    assert not finding_overview.matches(item, source_host="openrouter.ai")
    assert finding_overview.matches(item, search="groq")
    assert finding_overview.matches(item, search="llm-кредиты")
    assert not finding_overview.matches(item, search="mistral")


def test_filter_by_money_and_card() -> None:
    rich = _item(usd_total=100.0, card_requirement="none")
    poor = _item(usd_total=None, card_requirement="credit")
    assert finding_overview.matches(rich, has_usd=True, min_usd=50)
    assert not finding_overview.matches(poor, has_usd=True)
    assert finding_overview.matches(poor, has_usd=False)
    assert finding_overview.matches(rich, card="none")
    assert not finding_overview.matches(poor, card="none")


def test_summary_counts_and_money() -> None:
    items = [
        _item(claim_state="succeeded", usd_total=50.0),
        _item(claim_state="failed", usd_total=25.0),
        _item(claim_state="waiting_owner", usd_total=None),
        _item(claim_state="none", usd_total=100.0, source_host="openrouter.ai"),
    ]
    summary = finding_overview.summary(items)
    assert summary["total"] == 4
    assert summary["taken"] == 1
    assert summary["failed"] == 1
    assert summary["pending"] == 1
    assert summary["untouched"] == 1
    assert summary["expected_usd"] == 175.0
    assert summary["taken_usd"] == 50.0
    assert summary["by_source"]["console.groq.com"]["count"] == 3
    assert summary["by_source"]["openrouter.ai"]["count"] == 1
    assert summary["by_kind"]["API-ключ / LLM"]["count"] == 4
