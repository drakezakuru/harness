"""Anti-laziness contract: injected once, never duplicated, visible to a reviewer."""

from __future__ import annotations

from sqwidix.anti_lazy import (
    ANTI_LAZY_PLACEHOLDER,
    ANTI_LAZY_TEXT,
    ANTI_LAZY_VERSION,
    materialize_anti_lazy,
    with_anti_lazy,
)
from sqwidix.loop import system_prompt
from sqwidix.validation_policy import VALIDATION_POLICY_TEXT, roy_prompt


def test_version_and_text_shape():
    assert ANTI_LAZY_VERSION == "anti-lazy-v1"
    assert "КОНТРАКТ ДОДЕЛКИ" in ANTI_LAZY_TEXT
    # Каждый из восьми пунктов на месте: контракт не должен «усохнуть» при правке.
    for n in range(1, 9):
        assert f"{n}. " in ANTI_LAZY_TEXT
    assert "COMPLETION: DONE" in ANTI_LAZY_TEXT


def test_system_prompt_has_contract_exactly_once():
    prompt = system_prompt("coder", frozenset({"finish"}))
    assert prompt.count(ANTI_LAZY_TEXT) == 1
    assert prompt.count(VALIDATION_POLICY_TEXT) == 1


def test_roy_prompt_has_both_policies_once():
    text = roy_prompt("преамбула роя", "задание")
    assert text.count(ANTI_LAZY_TEXT) == 1
    assert text.count(VALIDATION_POLICY_TEXT) == 1
    assert "преамбула роя" in text and "задание" in text


def test_roy_prompt_is_idempotent():
    """Повторный проход не должен накапливать копии (resume берёт сохранённый промпт)."""
    first = roy_prompt("p", "t")
    second = roy_prompt(first, "t")
    assert second.count(ANTI_LAZY_TEXT) == 1
    assert second.count(VALIDATION_POLICY_TEXT) == 1


def test_with_anti_lazy_keeps_existing_copy():
    already = "текст\n\n" + ANTI_LAZY_TEXT
    assert with_anti_lazy(already) == already
    assert with_anti_lazy("") == ANTI_LAZY_TEXT


def test_materialize_replaces_placeholder():
    out = materialize_anti_lazy("seed {{ANTI_LAZY_POLICY}} tail")
    assert ANTI_LAZY_PLACEHOLDER not in out
    assert ANTI_LAZY_TEXT in out
    assert out.startswith("seed ") and out.endswith(" tail")
