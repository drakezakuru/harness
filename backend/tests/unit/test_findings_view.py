"""FIND-06: фильтры, «жирные» находки, сводка и безопасный экспорт (без БД)."""

import csv
import io
import uuid

import pytest
from pydantic import ValidationError

from swarmdeck.services.findings_view import (
    CSV_COLUMNS,
    FindingFilter,
    csv_cell,
    filter_findings,
    is_hot,
    md_escape,
    public_url,
    summarize_run,
    to_csv,
    to_markdown,
)
from swarmdeck.wire.c10_findings import (
    FindingRevision,
    IngestKind,
    IngestResult,
    OfferAssessment,
    OfferTerms,
)

DIGEST = "sha256:" + "a" * 64


def card(*, worth=None, verified=False, status="new", verification=None, **terms_kw) -> FindingRevision:
    terms = {
        "service_id": "acme", "service_name": "Acme", "canonical_url": "https://acme.example/free", "offer_kind": "llm",
        "description": "d", "amounts": [{"amount": "80", "unit": "usd", "period": "once"}],
    }
    terms.update(terms_kw)
    status_value = verification or ("confirmed_terms" if verified else "unconfirmed")
    return FindingRevision(
        finding_id=str(uuid.uuid4()), revision="1", offer_identity_id=str(uuid.uuid4()), offer_revision_id=str(uuid.uuid4()),
        normalization_version="1", material_digest=DIGEST, previous_offer_revision_id=None, change_summary=None,
        status=status, favorite=False, verification_status=status_value, verified_live=verified,
        verified_at="2026-10-09T10:00:00.000000Z" if verified else None,
        evidence_ids=[str(uuid.uuid4())] if verified else [], terms=OfferTerms.model_validate(terms),
        assessment=OfferAssessment(worth_score=worth),
    )


def test_only_no_card_lets_through_none_and_never_unknown():
    none, unknown, debit = card(card_requirement="none"), card(), card(card_requirement="debit")
    kept = filter_findings([none, unknown, debit], FindingFilter(only_no_card=True))
    assert kept == [none]


def test_geo_filter_is_strict_about_unknown_and_respects_deny_lists():
    open_world = card(geo_allow=[])
    us_only = card(geo_allow=["US"])
    unknown = card()
    denied = card(geo_allow=["US", "DE"], geo_deny=["DE"])
    flt = FindingFilter(geo_country="DE")
    assert filter_findings([open_world, us_only, unknown, denied], flt) == [open_world]  # неизвестное и запрет не проходят
    assert filter_findings([us_only, denied], FindingFilter(geo_country="US")) == [us_only, denied]
    with pytest.raises(ValidationError):
        FindingFilter(geo_country="us")


def test_kind_status_verified_and_expired_filters_combine():
    llm, hosting = card(), card(offer_kind="hosting")
    taken = card(status="taken")
    verified = card(verified=True)
    expired = card(verification="expired")
    assert filter_findings([llm, hosting], FindingFilter(offer_kinds=["hosting"])) == [hosting]
    assert filter_findings([llm, taken], FindingFilter(statuses=["taken"])) == [taken]
    assert filter_findings([llm, verified], FindingFilter(verified_only=True)) == [verified]
    assert filter_findings([llm, expired]) == [llm]  # просроченные по умолчанию скрыты
    assert filter_findings([llm, expired], FindingFilter(hide_expired=False)) == [llm, expired]
    with pytest.raises(ValidationError):
        FindingFilter(unknown_option=True)


def test_a_card_is_hot_only_when_confirmed_and_scored_above_the_threshold():
    assert is_hot(card(verified=True, worth=8)) is True
    assert is_hot(card(verified=True, worth=7)) is True
    assert is_hot(card(verified=True, worth=6)) is False
    assert is_hot(card(verified=False, worth=10)) is False  # не подтверждена
    assert is_hot(card(verified=True, worth=None)) is False  # оценка не посчитана — не «жирная»
    assert is_hot(card(verified=True, worth=6), threshold=5) is True


def test_the_run_summary_counts_every_outcome_separately():
    unconfirmed, confirmed = card(), card(verified=True)
    results = [
        IngestResult(kind=IngestKind.created, finding=unconfirmed),
        IngestResult(kind=IngestKind.created, finding=confirmed),
        IngestResult(kind=IngestKind.enriched, finding=confirmed),
        IngestResult(kind=IngestKind.suppressed, finding=None),
        IngestResult(kind=IngestKind.suppressed, finding=None),
        IngestResult(kind=IngestKind.uncertain, finding=None),
        IngestResult(kind=IngestKind.unchanged, finding=confirmed),
    ]
    assert summarize_run(results) == {
        "new": 2, "updated": 1, "unchanged": 1, "suppressed": 2, "uncertain": 1, "new_unconfirmed": 1,
    }
    assert summarize_run([])["new"] == 0


@pytest.mark.parametrize("prefix", ["=", "+", "-", "@", "\t", "\r"])
def test_csv_cells_that_could_be_formulas_are_neutralised(prefix):
    assert csv_cell(prefix + "SUM(A1:A9)") == "'" + prefix + "SUM(A1:A9)"
    assert csv_cell("обычный текст") == "обычный текст" and csv_cell("5 usd") == "5 usd"


def test_the_csv_export_is_parseable_formula_safe_and_keeps_amounts_apart():
    nasty = card(
        service_name='=HYPERLINK("http://evil","x")', canonical_url="https://user:pass@acme.example/free?token=abc#frag",
        amounts=[{"amount": "80", "unit": "usd", "period": "once"}, {"amount": "5", "unit": "usd", "period": "month"},
                 {"amount": None, "unit": "credits", "unit_label": "кредиты"}],
        card_requirement="none", geo_allow=[],
    )
    text = to_csv([nasty, card()])
    rows = list(csv.DictReader(io.StringIO(text)))
    assert list(rows[0]) == list(CSV_COLUMNS) and len(rows) == 2
    first = rows[0]
    assert first["service"].startswith("'=") and first["amounts"] == "80 usd once; 5 usd month; ? кредиты unknown"
    assert first["url"] == "https://acme.example/free"  # без учётных данных, параметров и фрагмента
    assert "pass" not in text and "token=abc" not in text and "frag" not in text
    assert first["geo_allow"] == "без ограничений" and rows[1]["geo_allow"] == "?" and rows[1]["card_requirement"] == "unknown"
    assert to_csv([]).strip() == ",".join(CSV_COLUMNS)


def test_the_markdown_export_never_carries_html_or_live_markup():
    evil = card(service_name="<script>alert(1)</script> | **жирный** `код` [x](javascript:1)", canonical_url="javascript:alert(1)")
    text = to_markdown([evil])
    assert "<script>" not in text and "&lt;script&gt;" in text
    assert "[x](" not in text and "**жирный**" not in text and "`код`" not in text
    body = text.splitlines()[2]
    assert body.count("|") - body.count("\\|") == 8  # ровно семь ячеек: «|» из данных экранирован
    assert text.splitlines()[0].startswith("| Сервис") and to_markdown([]).count("\n") == 2
    assert public_url("javascript:alert(1)") == "" and public_url("ftp://acme.example/x") == "" and public_url("https:///nohost") == ""


def test_md_escape_collapses_whitespace_and_escapes_ampersands():
    assert md_escape("a\n b\t& c") == "a b &amp; c"
