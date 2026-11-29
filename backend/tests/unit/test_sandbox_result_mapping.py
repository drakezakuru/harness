"""SandboxActuator._result_for и _task_directory: исход контейнера и результат кодера сводятся к одному из трёх исходов; каталог задачи создаётся безопасно."""

import json
import uuid
from pathlib import Path

import pytest

from swarmdeck.runtime import sandbox
from swarmdeck.runtime.containers import ContainerState

RUN, TASK = "run-1", "task-1"


def actuator(taskdir=None, workroot=None):
    item = object.__new__(sandbox.SandboxActuator)
    item._taskdirs = {RUN: taskdir}
    item._task_ids = {RUN: TASK}
    item._workroot = workroot
    return item


def result(tmp_path, **over):
    body = {"run_id": RUN, "task_id": TASK, "outcome": "completed", "summary": "готово", "limitations": ["медленно"], "files": ["out.txt"], **over}
    (tmp_path / ".swarmdeck").mkdir(exist_ok=True)
    (tmp_path / ".swarmdeck" / "result.json").write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "out.txt").write_text("x", encoding="utf-8")
    return tmp_path


def run(item, state):
    return item._result_for(RUN, None, state)


def test_oom_wins_over_any_result(tmp_path):
    outcome, _, limits = run(actuator(result(tmp_path)), ContainerState("oom", 137))
    assert (outcome, limits) == ("failed", ["oom"])


def test_a_missing_or_foreign_result_is_invalid(tmp_path):
    assert run(actuator(tmp_path), ContainerState("exited", 0))[2] == ["invalid_result"]
    assert run(actuator(result(tmp_path, run_id="other")), ContainerState("exited", 0))[2] == ["invalid_result"]
    assert run(_without_ids(), ContainerState("exited", 0))[2] == ["invalid_result"]


def _without_ids():
    item = object.__new__(sandbox.SandboxActuator)
    item._taskdirs, item._task_ids = {}, {}
    return item


def test_a_listed_file_that_is_missing_makes_the_result_invalid(tmp_path):
    taskdir = result(tmp_path, files=["absent.txt"])
    assert run(actuator(taskdir), ContainerState("exited", 0))[2] == ["invalid_result"]


@pytest.mark.parametrize(
    ("declared", "exit_code", "expected"),
    [
        ("completed", 0, "completed"),
        ("completed", 1, "failed"),
        ("partial", 1, "partial"),
        ("failed", 0, "failed"),
    ],
)
def test_declared_outcome_is_checked_against_the_exit_code(tmp_path, declared, exit_code, expected):
    outcome, summary, limits = run(actuator(result(tmp_path, outcome=declared)), ContainerState("exited", exit_code))
    assert outcome == expected
    if declared != "completed" or exit_code == 0:
        assert summary == "готово" and limits == ["медленно"]
    else:
        assert limits == ["executor_error"]


def test_task_directory_is_private_unique_and_inside_the_workroot(tmp_path):
    root = tmp_path / "work"
    item = actuator(workroot=root)
    created = item._task_directory(uuid.UUID(int=7))
    assert created.parent == root.resolve() and created.stat().st_mode & 0o777 == 0o700
    with pytest.raises(ValueError, match="already exists"):
        item._task_directory(uuid.UUID(int=7))


def test_a_symlinked_workroot_is_refused(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(ValueError):
        actuator(workroot=link)._task_directory(uuid.UUID(int=1))
    assert list(Path(real).iterdir()) == []
