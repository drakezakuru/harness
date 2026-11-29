"""FIND-06 (границы): строгая типизация фильтра, пустые списки, флаг против текста статуса, пороги «жирности», сводка без карточки, нормализация ссылок и дефолты строк экспорта."""

import csv
import io
import uuid

import pytest
from pydantic import ValidationError

from swarmdeck.services.findings_view import (
    CSV_COLUMNS,
    HOT_WORTH_THRESHOLD,
    FindingFilter,
    _amount_text,
    _list_text,
    _row,
    csv_cell,
    filter_findings,
    is_hot,
    matches,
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
MD_HEADER = "| Сервис | Вид | Суммы | Карта | Проверка | Статус | Ссылка |\n|---|---|---|---|---|---|---|\n"


def card(*, worth=None, verified=False, status="new", verification=None, favorite=False, **terms_kw) -> FindingRevision:
    terms = {
        "service_id": "acme", "service_name": "Acme", "canonical_url": "https://acme.example/free", "offer_kind": "llm",
        "description": "d", "amounts": [{"amount": "80", "unit": "usd", "period": "once"}],
    }
    terms.update(terms_kw)
    status_value = verification or ("confirmed_terms" if verified else "unconfirmed")
    return FindingRevision(
        finding_id=str(uuid.uuid4()), revision="1", offer_identity_id=str(uuid.uuid4()), offer_revision_id=str(uuid.uuid4()),
        normalization_version="1", material_digest=DIGEST, previous_offer_revision_id=None, change_summary=None,
        status=status, favorite=favorite, verification_status=status_value, verified_live=verified,
        verified_at="2026-10-09T10:00:00.000000Z" if verified else None,
        evidence_ids=[str(uuid.uuid4())] if verified else [], terms=OfferTerms.model_validate(terms),
        assessment=OfferAssessment(worth_score=worth),
    )


def test_filter_defaults_are_permissive_except_expired_and_model_is_frozen():
    flt = FindingFilter()
    assert (flt.offer_kinds, flt.statuses, flt.geo_country) == (None, None, None)
    assert (flt.only_no_card, flt.verified_only, flt.hide_expired) == (False, False, True)
    with pytest.raises(ValidationError):
        flt.hide_expired = False  # frozen: фильтр — значение, а не изменяемое состояние


@pytest.mark.parametrize("bad", [
    {"geo_country": "USA"}, {"geo_country": "U1"}, {"geo_country": ""}, {"geo_country": 123},
    {"only_no_card": 1}, {"verified_only": "true"}, {"hide_expired": 0},
    {"offer_kinds": ["nope"]}, {"statuses": ["bogus"]},
])
def test_filter_rejects_loosely_typed_or_out_of_domain_values(bad):
    with pytest.raises(ValidationError):
        FindingFilter(**bad)


def test_empty_filter_lists_match_nothing_unlike_none():
    one = card()
    assert filter_findings([one], FindingFilter(offer_kinds=[])) == []  # None — «любой», [] — «ни одного»
    assert filter_findings([one], FindingFilter(statuses=[])) == []
    assert filter_findings([one], FindingFilter(offer_kinds=["llm"], statuses=["new"])) == [one]


def test_geo_filter_fails_closed_when_allow_list_is_unknown():
    flt = FindingFilter(geo_country="US")
    assert matches(card(), flt) is False  # geo_allow None — неизвестное гео не проходит
    assert matches(card(geo_deny=["US"]), flt) is False  # один лишь deny-лист ничего не доказывает
    assert matches(card(geo_deny=["US"]), FindingFilter(geo_country="DE")) is False  # даже для незапрещённой страны
    assert matches(card(geo_allow=["DE"]), flt) is False  # страна не из allow-листа


def test_geo_deny_wins_over_allow_for_the_same_country():
    both = card(geo_allow=["US"], geo_deny=["US"])
    assert matches(both, FindingFilter(geo_country="US")) is False


def test_verified_only_trusts_the_live_flag_not_the_status_text():
    text_only = card(verified=False, verification="confirmed_terms")  # статус «confirmed», флага нет
    assert matches(text_only, FindingFilter(verified_only=True)) is False
    flag_only = card(verified=True, verification="unconfirmed")  # флаг есть, текст статуса отстал
    assert matches(flag_only, FindingFilter(verified_only=True)) is True
    assert matches(text_only, FindingFilter()) is True  # без фильтра verified_only карточка видна


def test_hide_expired_hides_only_the_expired_status():
    changed, unconfirmed = card(verification="changed_terms"), card(verification="unconfirmed")
    assert filter_findings([changed, unconfirmed]) == [changed, unconfirmed]  # changed_terms — не «просрочено»
    expired = card(verification="expired")
    assert filter_findings([expired], FindingFilter()) == []
    assert matches(expired, FindingFilter(hide_expired=False, verified_only=True)) is False  # verified_only независим


def test_filter_findings_consumes_a_generator_once_and_returns_a_list():
    fresh, expired = card(), card(verification="expired")
    kept = filter_findings(iter([fresh, expired]))  # фильтр по умолчанию: hide_expired=True
    assert kept == [fresh] and isinstance(kept, list)


def test_all_filter_conditions_must_hold_together():
    flt = FindingFilter(offer_kinds=["llm"], statuses=["new"], only_no_card=True, verified_only=True, geo_country="US")
    ok = dict(verified=True, card_requirement="none", geo_allow=["US"])
    assert matches(card(**ok), flt) is True
    assert matches(card(**{**ok, "offer_kind": "hosting"}), flt) is False
    assert matches(card(**{**ok, "status": "skip"}), flt) is False
    assert matches(card(**{**ok, "card_requirement": "debit"}), flt) is False
    assert matches(card(**{**ok, "verified": False}), flt) is False
    assert matches(card(**{**ok, "geo_allow": ["DE"]}), flt) is False


def test_hot_threshold_is_keyword_only_and_zero_is_a_real_score():
    assert HOT_WORTH_THRESHOLD == 7
    with pytest.raises(TypeError):
        is_hot(card(verified=True, worth=7), 7)  # порог — только именованный аргумент
    assert is_hot(card(verified=True, worth=0), threshold=0) is True  # 0 — посчитанная оценка, а не «нет оценки»
    assert is_hot(card(verified=False, worth=0), threshold=0) is False
    assert is_hot(card(verified=True, worth=10), threshold=10) is True
    assert is_hot(card(verified=True, worth=9), threshold=10) is False


def test_summary_of_an_empty_run_has_every_key_at_zero():
    assert summarize_run([]) == {
        "new": 0, "updated": 0, "unchanged": 0, "suppressed": 0, "uncertain": 0, "new_unconfirmed": 0,
    }


def test_summary_counts_created_without_a_card_but_never_as_unconfirmed():
    orphan = IngestResult(kind=IngestKind.created, finding=None)
    assert summarize_run([orphan])["new"] == 1
    assert summarize_run([orphan])["new_unconfirmed"] == 0  # нет карточки — нечему быть неподтверждённой
    enriched_unverified = IngestResult(kind=IngestKind.enriched, finding=card(verified=False))
    summary = summarize_run((orphan, enriched_unverified))  # принимает любую Sequence, в том числе tuple
    assert summary["new"] == 1 and summary["updated"] == 1 and summary["new_unconfirmed"] == 0
    with pytest.raises(ValidationError):
        IngestResult(kind=IngestKind.created)  # поле finding обязательно (хоть и допускает None)


@pytest.mark.parametrize(("url", "expected"), [
    ("", ""),
    ("//example.com/x", ""),  # без схемы — не ссылка для экспорта
    ("mailto:a@b.c", ""),
    ("https://example.com", "https://example.com"),  # пустой путь допустим
    ("http://example.com:80/a?b#c", "http://example.com:80/a"),  # порт сохраняется, даже стандартный
    ("HTTPS://User@EXAMPLE.com:8443/PaTh?x=1#y", "https://example.com:8443/PaTh"),  # регистр пути не трогаем
])
def test_public_url_normalizes_and_strips_private_parts(url, expected):
    assert public_url(url) == expected


def test_amount_text_empty_list_and_empty_label_fallback():
    assert _amount_text(card(amounts=[])) == ""
    unlabeled = card(amounts=[{"amount": "5", "unit": "other", "unit_label": "", "period": "once"}])
    assert _amount_text(unlabeled) == "5 other once"  # пустая подпись — не подпись, берётся код единицы


def test_list_text_distinguishes_unknown_unrestricted_and_known():
    assert _list_text(None) == "?"
    assert _list_text([]) == "без ограничений"
    assert _list_text(["US"]) == "US"
    assert _list_text(["US", "DE"]) == "US,DE"


def test_row_has_all_columns_and_shows_raw_defaults_for_missing_values():
    assert len(_row(card())) == len(CSV_COLUMNS)
    plain = _row(card())
    assert (plain[7], plain[9], plain[11]) == ("?", "", "no")  # expires_at, verified_at, favorite
    full = _row(card(verified=True, favorite=True, expires_at="2027-01-01T00:00:00.000000Z",
                     geo_allow=["US", "DE"], geo_deny=["CN"]))
    assert full[5:] == ["US,DE", "CN", "2027-01-01T00:00:00.000000Z",
                        "confirmed_terms", "2026-10-09T10:00:00.000000Z", "new", "yes", "https://acme.example/free"]


def test_csv_cell_leaves_empty_and_mid_string_prefixes_alone():
    assert csv_cell("") == ""  # пустая ячейка не получает апостроф
    assert csv_cell("a=b") == "a=b"  # опасен только первый символ
    assert csv_cell("'=x") == "'=x"  # уже нейтрализованная ячейка не дублирует апостроф


def test_csv_round_trips_cells_with_commas_quotes_and_newlines():
    nasty = card(service_name='A, "B"\nC')
    rows = list(csv.DictReader(io.StringIO(to_csv([nasty]))))
    assert len(rows) == 1 and rows[0]["service"] == 'A, "B"\nC'  # кавычки удвоены, поле процитировано
    assert rows[0]["favorite"] == "no" and rows[0]["verified_at"] == "" and rows[0]["expires_at"] == "?"


def test_csv_row_values_for_optional_fields():
    full = card(verified=True, favorite=True, expires_at="2027-01-01T00:00:00.000000Z", geo_allow=["US", "DE"])
    row = list(csv.DictReader(io.StringIO(to_csv([full]))))[0]
    assert row["favorite"] == "yes" and row["verified_at"] == "2026-10-09T10:00:00.000000Z"
    assert row["expires_at"] == "2027-01-01T00:00:00.000000Z" and row["geo_allow"] == "US,DE" and row["geo_deny"] == "?"


def test_markdown_shape_for_zero_one_and_two_rows():
    assert to_markdown([]) == MD_HEADER  # без строк — только шапка, лишнего перевода строки нет
    one = to_markdown([card()])
    assert one == MD_HEADER + "| Acme | llm | 80 usd once | unknown | unconfirmed | new | https://acme.example/free |\n"
    two = to_markdown([card(), card()])
    assert len(two.splitlines()) == 4 and two.endswith("\n")


def test_markdown_leaves_an_empty_link_cell_for_a_non_exportable_url():
    line = to_markdown([card(canonical_url="ftp://x/y")]).splitlines()[-1]
    assert line == "| Acme | llm | 80 usd once | unknown | unconfirmed | new |  |"


def test_markdown_escapes_a_pipe_inside_the_link_itself():
    line = to_markdown([card(canonical_url="https://h.example/x|y?z")]).splitlines()[-1]
    assert line.endswith("| https://h.example/x\\|y |")  # ссылка тоже проходит md_escape
    assert line.count("|") - line.count("\\|") == 8  # структурные «|» — только разделители семи ячеек


def test_md_escape_edge_inputs():
    assert md_escape("") == ""
    assert md_escape("   ") == ""  # строка из одних пробелов схлопывается в пустую
    assert md_escape("\\") == "\\\\"  # обратный слэш экранируется первым, до остальных замен
    assert md_escape("&lt;") == "&amp;lt;"  # уже готовая сущность не превращается обратно в тег
