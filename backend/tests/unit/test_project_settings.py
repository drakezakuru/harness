"""Настройки проекта: валидация regex/пути и маскировка на образцах ключей."""

import pytest

from swarmdeck.services import masking, projects
from swarmdeck.wire.errors import SwarmError


def test_sample_keys_are_masked_and_other_text_kept():
    text = "ключ sk-abcdefghijklmnop1234 и ghp_abcdefghijklmnopqrstu, AKIAABCDEFGHIJKLMNOP; обычный текст"
    out = masking.mask(text, masking.SAMPLE_PATTERNS)
    assert out == f"ключ {masking.MASK} и {masking.MASK}, {masking.MASK}; обычный текст"


def test_no_patterns_means_no_change():
    assert masking.mask_value({"a": ["sk-abcdefghijklmnop1234"]}, []) == {"a": ["sk-abcdefghijklmnop1234"]}


def test_mask_value_walks_nested_structures():
    out = masking.mask_value({"a": ["x sk-abcdefghijklmnop1234"], "n": 5}, list(masking.SAMPLE_PATTERNS))
    assert out == {"a": [f"x {masking.MASK}"], "n": 5}


@pytest.mark.parametrize("bad", ["(", "a" * 201, "", "x*", 5])
def test_bad_patterns_rejected(bad):
    with pytest.raises(SwarmError):
        masking.validate_patterns([bad])


def test_too_many_patterns_rejected():
    with pytest.raises(SwarmError):
        masking.validate_patterns(["a"] * 21)


def test_valid_patterns_pass():
    assert masking.validate_patterns([r"sk-\w+"]) == [r"sk-\w+"]


@pytest.mark.parametrize("path", ["rel/dir", "/a/../b", "/a\x00b", "/" + "a" * 1100, 5])
def test_bad_workdir_rejected(path):
    with pytest.raises(SwarmError):
        projects.validate_workdir(path)


def test_workdir_normalised_and_optional():
    assert projects.validate_workdir("/srv/p/") == "/srv/p"
    assert projects.validate_workdir("") is None and projects.validate_workdir(None) is None
