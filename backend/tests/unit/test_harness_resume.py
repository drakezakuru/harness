"""Продолжение harness-попытки: что считается возобновляемым.

Что защищает: после падения процесса попытка продолжается только если есть незавершённый чекпоинт
и рабочая папка. Иначе запуск идёт с чистого входа — «продолжить» без файлов значило бы вернуть
агенту разговор без его правок. Отдельно: завершённый чекпоинт не возобновляется (resume_task его отвергнет).
"""

import json
from pathlib import Path

from swarmdeck.runtime.harness import HARNESS_SESSION_ID, HarnessActuator


def layout(root: Path) -> Path:
    """Каталог попытки: runs/<task_id>/attempt-<N>."""
    return root / "task" / "attempt-1"


def put_checkpoint(attempt: Path, **overrides) -> None:
    session = attempt / "session" / HARNESS_SESSION_ID
    session.mkdir(parents=True, exist_ok=True)
    data = {"version": 1, "goal": "сделать работу", "finished": False, **overrides}
    (session / "checkpoint.json").write_text(json.dumps(data), encoding="utf-8")


def make_work(attempt: Path) -> None:
    (attempt / "work" / "src").mkdir(parents=True, exist_ok=True)


def can_resume(attempt: Path) -> bool:
    # Метод не зависит от полей актуатора: проверяем его напрямую, не поднимая весь стек с БД.
    return HarnessActuator._can_resume(object(), attempt)


def test_resume_requires_both_an_unfinished_checkpoint_and_the_work_directory(tmp_path):
    attempt = layout(tmp_path)
    assert not can_resume(attempt)  # ничего нет

    put_checkpoint(attempt)
    assert not can_resume(attempt)  # чекпоинт есть, работы нет: продолжать нечего

    make_work(attempt)
    assert can_resume(attempt)  # незавершённая попытка с работой


def test_a_finished_checkpoint_is_not_resumed(tmp_path):
    attempt = layout(tmp_path)
    make_work(attempt)
    put_checkpoint(attempt, finished=True)
    assert not can_resume(attempt)  # resume_task отверг бы такую сессию


def test_a_broken_or_foreign_checkpoint_falls_back_to_a_clean_start(tmp_path):
    attempt = layout(tmp_path)
    make_work(attempt)
    session = attempt / "session" / HARNESS_SESSION_ID
    session.mkdir(parents=True, exist_ok=True)

    (session / "checkpoint.json").write_text("{не json", encoding="utf-8")
    assert not can_resume(attempt)  # битый файл: чистый вход честнее падения

    (session / "checkpoint.json").write_text(json.dumps(["не объект"]), encoding="utf-8")
    assert not can_resume(attempt)

    (session / "checkpoint.json").write_text(json.dumps({"version": 1, "goal": "   "}), encoding="utf-8")
    assert not can_resume(attempt)  # без цели продолжать нечего


def test_the_session_name_no_longer_depends_on_the_run(tmp_path):
    """Раньше имя сессии содержало run_id, поэтому каждая попытка начиналась с пустой сессии."""
    attempt = layout(tmp_path)
    make_work(attempt)
    put_checkpoint(attempt)
    assert (attempt / "session" / "session" / "checkpoint.json").is_file()
    assert HARNESS_SESSION_ID == "session"  # постоянное имя внутри каталога попытки