"""Политика автоответчика: что закрывается без владельца, а что ждёт человека."""

from __future__ import annotations

from swarmdeck.services import waits_responder

CHOICES_RESTART_FIRST = [
    {"choice_id": "11111111-1111-1111-1111-111111111111", "label": "Освободить/перезапустить сессию браузера — повторить шаги"},
    {"choice_id": "22222222-2222-2222-2222-222222222222", "label": "Закрыть задачу как partial с фиксацией блокировки"},
]


def test_browser_young_restarts() -> None:
    action, choice, text, reason = waits_responder.decide(
        question="Браузерный ресурс занят: resource_wait",
        choices=CHOICES_RESTART_FIRST,
        age_seconds=60,
        give_up_seconds=1800,
    )
    assert action == "restart"
    assert choice == CHOICES_RESTART_FIRST[0]["choice_id"]
    assert text is None
    assert reason == "browser_restart"


def test_browser_old_goes_partial() -> None:
    action, choice, text, reason = waits_responder.decide(
        question="browser_navigate вернул resource_wait",
        choices=CHOICES_RESTART_FIRST,
        age_seconds=4000,
        give_up_seconds=1800,
    )
    assert action == "partial"
    assert choice == CHOICES_RESTART_FIRST[1]["choice_id"]
    assert reason == "browser_aged_partial"


def test_browser_without_choices_answers_text() -> None:
    action, choice, text, reason = waits_responder.decide(
        question="Ресурс занят: ожидайте", choices=[], age_seconds=10, give_up_seconds=1800
    )
    assert (action, choice, reason) == ("restart", None, "browser_restart_text")
    assert text


def test_unknown_outcome_is_partial() -> None:
    action, choice, text, reason = waits_responder.decide(
        question="Итог внешнего действия неизвестен (operation=abc)", choices=[], age_seconds=5, give_up_seconds=1800
    )
    assert (action, choice, reason) == ("partial", None, "unknown_outcome")
    assert text


def test_money_question_is_left_to_owner() -> None:
    action, choice, text, reason = waits_responder.decide(
        question="Нужна карта для старта триала, подтвердите оплату", choices=CHOICES_RESTART_FIRST, age_seconds=9999,
        give_up_seconds=10,
    )
    assert (action, choice, text, reason) == ("skip", None, None, "owner_only")


def test_account_question_is_left_to_owner() -> None:
    action, _choice, _text, reason = waits_responder.decide(
        question="Google заблокировал вход в аккаунт, нужен пароль владельца", choices=[], age_seconds=0,
        give_up_seconds=1800,
    )
    assert (action, reason) == ("skip", "owner_only")


def test_classify_money_wins_over_browser() -> None:
    # Карта требует решения владельца: даже рядом с браузерным блокером вопрос не закрываем автоматически.
    assert waits_responder.classify("браузер занят, нужна карта") == "owner_only"


def test_classify_give_up_without_tool() -> None:
    assert waits_responder.classify("Мне не выдан ни один инструмент доступа к вебу") == "no_tool"


def test_gave_up_goes_partial_without_restart() -> None:
    action, choice, text, reason = waits_responder.decide(
        question="Не могу открыть страницу: браузер занят", choices=[], age_seconds=1200, give_up_seconds=1800
    )
    # «не могу открыть» — уже признание, что инструмента нет: повтор не нужен.
    assert (action, choice, reason) == ("partial", None, "no_tool_partial")
    assert text


def test_gave_up_uses_partial_choice_when_present() -> None:
    action, choice, _text, reason = waits_responder.decide(
        question="Браузер недоступен, не смог открыть", choices=CHOICES_RESTART_FIRST, age_seconds=1200,
        give_up_seconds=1800,
    )
    assert action == "partial"
    assert choice == CHOICES_RESTART_FIRST[1]["choice_id"]
    assert reason == "gave_up_partial"


def test_classify_returns_owner_for_unfamiliar() -> None:
    assert waits_responder.classify("Непонятная развилка: выбрать A или B") == "owner_only"
