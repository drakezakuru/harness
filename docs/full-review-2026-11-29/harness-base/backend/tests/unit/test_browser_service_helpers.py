"""services.browser: чистые помощники — хеш аргументов и очистка текста страницы (секреты, предел, пометки ограничений)."""

from swarmdeck.services import browser

SECRET = "sk-" + "a" * 40


def test_the_hash_is_stable_key_order_independent_and_sensitive_to_values():
    one = browser._hash({"mode": "interact", "purpose": "x", "ttl": 5})
    assert one == browser._hash({"ttl": 5, "purpose": "x", "mode": "interact"})
    assert one.startswith("sha256:") and len(one) == len("sha256:") + 64
    assert one != browser._hash({"mode": "interact", "purpose": "y", "ttl": 5})
    assert browser._hash("ё") == browser._hash("ё") != browser._hash("е")
    assert browser._hash({"t": object}) is not None  # непредставимое значение хешируется через str, а не падает


def test_none_text_is_none_without_limitations():
    assert browser._clean_text(None) == (None, [])


def test_plain_text_passes_unchanged_with_no_limitations():
    assert browser._clean_text("обычный текст страницы") == ("обычный текст страницы", [])


def test_text_over_the_limit_is_truncated_and_marked():
    cleaned, limits = browser._clean_text("я" * 50, max_chars=10)
    assert cleaned == "я" * 10 and limits == ["text_truncated"]
    exact, none = browser._clean_text("я" * 10, max_chars=10)
    assert exact == "я" * 10 and none == []


def test_a_secret_shaped_string_is_redacted_and_marked():
    cleaned, limits = browser._clean_text(f"токен {SECRET} конец")
    assert SECRET not in cleaned and "credentials_redacted" in limits


def test_values_typed_by_the_agent_are_removed_from_what_comes_back_and_marked_as_input_redacted():
    cleaned, limits = browser._clean_text("пароль hunter2-secret в поле", secrets=("hunter2-secret",))
    assert cleaned == "пароль [redacted] в поле" and limits == ["sensitive_input_redacted"]


def test_empty_typed_values_are_ignored_and_absent_ones_do_not_mark_anything():
    cleaned, limits = browser._clean_text("ничего", secrets=("", "нет-такого"))
    assert cleaned == "ничего" and limits == []


def test_typed_value_is_redacted_everywhere_and_all_limitations_can_combine():
    text = f"a b-secret a b-secret {SECRET} " + "z" * 100
    cleaned, limits = browser._clean_text(text, secrets=("b-secret",), max_chars=60)
    assert "b-secret" not in cleaned and SECRET not in cleaned and len(cleaned) == 60
    assert sorted(limits) == ["credentials_redacted", "sensitive_input_redacted", "text_truncated"]


def test_the_default_limit_is_the_module_constant():
    cleaned, limits = browser._clean_text("x" * (browser._MAX_TEXT_CHARS + 5))
    assert len(cleaned) == browser._MAX_TEXT_CHARS and "text_truncated" in limits


def test_forbidden_is_a_plain_forbidden_error():
    error = browser._forbidden()
    assert error.code.value == "forbidden"


async def test_replay_returns_the_stored_result_and_refuses_unclear_or_failed_operations():
    import uuid
    from datetime import UTC, datetime
    from types import SimpleNamespace

    import pytest

    from swarmdeck.wire.errors import ErrorCode, SwarmError
    from swarmdeck.wire.types import format_time

    service = object.__new__(browser.BrowserService)
    stored = {"session_id": str(uuid.UUID(int=1)), "revision": "2", "page_ref": None, "final_url": "https://a.example/", "observed_at": format_time(datetime(2026, 10, 13, 10, tzinfo=UTC)), "text": "т"}
    done = await service._replay(None, SimpleNamespace(state="succeeded", result=stored, external_operation_id=None))
    assert done.text == "т" and done.final_url == "https://a.example/"

    operation = uuid.UUID(int=7)
    for state in ("prepared", "dispatched", "unknown"):
        with pytest.raises(SwarmError) as unclear:
            await service._replay(None, SimpleNamespace(state=state, result=None, external_operation_id=operation))
        assert unclear.value.code is ErrorCode.operation_unknown
    with pytest.raises(SwarmError) as no_id:
        await service._replay(None, SimpleNamespace(state="unknown", result=None, external_operation_id=None))
    assert no_id.value.code is ErrorCode.operation_unknown
    with pytest.raises(SwarmError) as succeeded_without_result:
        await service._replay(None, SimpleNamespace(state="succeeded", result=None, external_operation_id=None))
    assert succeeded_without_result.value.code is ErrorCode.state_conflict
    with pytest.raises(SwarmError) as failed:
        await service._replay(None, SimpleNamespace(state="failed", result=None, external_operation_id=None))
    assert failed.value.code is ErrorCode.dependency_unavailable
