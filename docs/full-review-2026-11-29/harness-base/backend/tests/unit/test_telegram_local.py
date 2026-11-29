"""Local quality, media and source classification behavior."""

import io

import pytest
from PIL import Image

from swarmdeck.services.telegram import quality
from swarmdeck.services.telegram_emoji import ICONS, preview_sheet, render
from swarmdeck.services.telegram_ingestion import (
    classify,
    normalize_metrics,
)
from swarmdeck.services.telegram_media import render_emoji, square_png
from swarmdeck.wire.telegram import RUBRICS, Persona


@pytest.mark.parametrize("name", ["terminal", "check", "cross", "braces", "slash"])
def test_local_emoji_is_real_transparent_png(name):
    image = Image.open(io.BytesIO(render_emoji(name)))
    assert image.size == (100, 100)
    assert image.mode == "RGBA"
    assert image.getbbox() is not None


@pytest.mark.parametrize("name", [name for name, _ in ICONS])
def test_all_source_icons_render(name):
    content = render(name)
    image = Image.open(io.BytesIO(content))
    assert image.size == (100, 100)
    assert len(content) < 512 * 1024
    assert image.getbbox() is not None


def test_pack_preview_sheet():
    image = Image.open(io.BytesIO(preview_sheet()))
    assert image.size == (840, 360)


def test_avatar_crop_is_square_png():
    image = Image.new("RGB", (800, 400), "red")
    output = io.BytesIO()
    image.save(output, format="PNG")
    result = Image.open(io.BytesIO(square_png(output.getvalue())))
    assert result.size == (512, 512)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Раздача подписок", True),
        ("Оставь комментарий и получи кредиты", True),
        ("Просто обсуждаем дизайн", False),
    ],
)
def test_giveaway_classification_is_evidence_only(text, expected):
    result = classify(text)
    assert result["giveaway"] is expected
    assert result["requires_owner_review"]
    assert "actions" not in result


def test_missing_views_are_not_fabricated_zero():
    result = normalize_metrics({})
    assert result["views"] is None
    assert result["forwards"] is None


def test_signature_is_exact_and_last():
    body = "Факты проверены. " * 30
    assert quality(body + "\n#цифры\nПодпись", "#цифры", "Подпись")["passed"]
    assert not quality(body + "\n#цифры\nДругая", "#цифры", "Подпись")["passed"]


def test_persona_context_bounds_and_all_rubrics_are_present():
    assert Persona().context_messages == 30
    assert len(RUBRICS) == 7
