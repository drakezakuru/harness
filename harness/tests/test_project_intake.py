import pytest

from harness.project_intake import ProjectIntake


@pytest.mark.parametrize("text", [
    "Спланируй миграцию API, сохрани совместимость; готово, когда проходят контрактные тесты.",
    "Сопоставь публичные руководства по формату CSV и подготовь таблицу различий.",
    "Обнови документацию: структуру выбери сам, затем проверь все ссылки.",
    "Draft a maintenance guide from scratch; choose the examples yourself.",
])
def test_project_selection_preserves_the_owner_request(text):
    draft = ProjectIntake.choose(text)
    assert draft.project and draft.questions == ()
    goal = draft.goal("smart")
    assert text in goal and "Навык: autonomous-project" in goal
    assert "Решения и пределы:" in goal and "Готовность:" in goal


@pytest.mark.parametrize("text", ["Покажи версию проекта", "Fix the typo in project README"])
def test_plain_task_is_unchanged_unless_forced(text):
    draft = ProjectIntake.choose(text)
    assert not draft.project and not draft.questions and draft.goal("smart") == text
    assert ProjectIntake.choose(text, force=True).project


def test_only_explicit_blockers_need_answers_and_limits_survive_punctuation():
    draft = ProjectIntake.choose("Сравни форматы CSV и TSV. Источники не указаны; бюджет: ?")
    assert len(draft.questions) == 2
    with pytest.raises(ValueError, match="неразрешённые"):
        draft.goal("smart")
    for incomplete in ("да", "1) Публичные источники", "1)\n2) Бесплатно", "1) Публичные; 2) да"):
        with pytest.raises(ValueError):
            draft.resolve(incomplete)
    resolved = draft.resolve("1) Выбери сам; только публичные; 2) Без расходов")
    assert "Выбери сам; только публичные\n2) Без расходов" in resolved.goal("smart")
    assert not resolved.requires_confirmation("smart")
    assert resolved.requires_confirmation("always") and resolved.requires_confirmation("careful")


@pytest.mark.parametrize("text, required", [
    ("Сравни форматы: CSV и TSV", False),
    ("Сравни форматы : CSV и TSV", False),
    ("Проверь `credentials.json`:", True),
    ("Проверь `notes.txt:stream`:", True),
])
def test_prose_colons_do_not_hide_sensitive_paths(text, required):
    assert ProjectIntake.choose(text).requires_confirmation("smart") is required
