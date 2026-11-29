"""Вердикт finding-researcher: разбор итогового отчёта без базы."""

from __future__ import annotations

import inspect

import pytest

from swarmdeck.services import finding_verdicts as verdicts
from swarmdeck.services.finding_stages import Verdict
from swarmdeck.services.jobspecs import findings_verdicts as job


@pytest.mark.parametrize(
    ("summary", "expected"),
    [
        ("Сервис проверен.\n\nВердикт: стоящее", Verdict.worth),
        ("**Вердикт:** пустышка\n- обещали $50, дают $5", Verdict.empty),
        ("## Итог\nВердикт — нужны данные\n- нет официальной страницы", Verdict.needs_data),
        ("ВЕРДИКТ: СТОЯЩЕЕ", Verdict.worth),
        ("verdict: worth", Verdict.worth),
        ("VERDICT: empty", Verdict.empty),
        ("verdict: needs_data", Verdict.needs_data),
        ("Вердикт: нужны  данные", Verdict.needs_data),
    ],
)
def test_verdict_phrases_are_recognised(summary, expected):
    parsed = verdicts.parse_report(summary)
    assert parsed is not None and parsed.verdict is expected


def test_json_report_is_used_without_text_parsing():
    parsed = verdicts.parse_report('{"verdict": "worth", "reasons": ["официальный источник", "без карты"]}')
    assert parsed is not None and parsed.verdict is Verdict.worth
    assert parsed.reasons == ["официальный источник", "без карты"]


def test_the_last_verdict_wins():
    """В начале модели пересказывают задание; итоговый вердикт — последний."""
    parsed = verdicts.parse_report("Сначала казалось: Вердикт: пустышка.\n\nПроверил сайт.\n\nВердикт: стоящее")
    assert parsed is not None and parsed.verdict is Verdict.worth


def test_reasons_follow_the_verdict_line():
    parsed = verdicts.parse_report("Вердикт: пустышка\n- сумма меньше обещанной\n- обязательный депозит")
    assert parsed is not None and parsed.reasons == ["сумма меньше обещанной", "обязательный депозит"]


def test_a_verdict_without_reasons_gets_a_default_reason():
    parsed = verdicts.parse_report("Вердикт: стоящее")
    assert parsed is not None and parsed.reasons == ["вердикт проверяльщика: worth"]


@pytest.mark.parametrize(
    "summary",
    [
        None,
        "",
        "проверил, но ничего не понял",
        "Вердикт: не пустышка",  # отрицание — не один из трёх ответов: не угадываем
        "Вердикт: почти стоящее",
        "{не json",
    ],
)
def test_a_report_without_a_verdict_is_not_guessed(summary):
    assert verdicts.parse_report(summary) is None


def test_the_verdict_job_is_registered_every_minute_without_network():
    assert job.NAME == "findings_verdicts"
    assert job.SCHEDULE["expression"] == "* * * * *"
    assert job.NEEDS_NETWORK is False
    assert not inspect.iscoroutinefunction(job.handler)  # `discover_specs` ждёт JobSpec, а не корутину


def test_a_long_cyrillic_reason_fits_the_assessment_field():
    """`Short` — 512 байт, а кириллица занимает два байта: обрезаем по байтам, иначе карточка не прочитается."""
    parsed = verdicts.parse_report("Вердикт: стоящее\n- " + "очень длинная причина " * 100)
    assert parsed is not None
    assert all(len(reason.encode("utf-8")) <= 512 for reason in parsed.reasons)
