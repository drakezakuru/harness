"""S134-02: делегирование child-разговором — target, isolation, brief, note, parent id.

Проверяется поверхность ``ChildManager.spawn`` без модели и сети: cloud без сервера
не деградирует в local, worktree требует бриф, деградация worktree→shared требует
``isolation_note`` и видна событием, ``parent_conversation_id`` валидируется и попадает
в отчёт/recipe, а модельный spawn не может породить implementer (F-01 4.3.7).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness.children import (
    ROLES,
    ChildManager,
    ChildReport,
    normalize_brief,
)
from harness.limits import Limits
from harness.port import ToolError

BRIEF = {
    "objective": "исправить модуль",
    "files": ["harness/src/harness/example.py"],
    "done_when": ["тесты зелёные"],
    "checks": ["pytest_example"],
}


def _manager(tmp_path: Path, runner=None, **kwargs) -> ChildManager:
    calls: list[dict] = []

    def default_runner(child_id, role, goal, depth, rights, **params):
        calls.append({"child_id": child_id, "role": role, "goal": goal, **params})
        return ChildReport(child_id, role, "готово", False, "finish")

    manager = ChildManager(
        runner or default_runner, Limits(), depth=0, parent_rights=ROLES["lead"],
        owner="root", **kwargs,
    )
    manager._test_calls = calls  # type: ignore[attr-defined]
    return manager


def test_cloud_without_server_is_target_unavailable_without_local_fallback(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    with pytest.raises(ToolError, match="target_unavailable"):
        manager.spawn("researcher", "найди", target="cloud", brief=BRIEF)
    assert manager._test_calls == []  # type: ignore[attr-defined]
    assert manager.zone_context("root.1") is None


def test_cloud_never_falls_back_even_with_brief(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    with pytest.raises(ToolError, match="target_unavailable"):
        manager.spawn("researcher", "найди", target="cloud", isolation="worktree", brief=BRIEF)
    with pytest.raises(ToolError, match="target_unavailable"):
        manager.spawn("researcher", "найди", target="cloud", isolation="shared", brief=BRIEF)


def test_explicit_worktree_requires_self_contained_brief(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    with pytest.raises(ToolError, match="brief обязателен"):
        manager.spawn("coder", "пиши", isolation="worktree")
    with pytest.raises(ToolError, match="brief.objective"):
        manager.spawn("coder", "пиши", isolation="worktree", brief={"files": ["a.py"], "done_when": ["ok"]})
    with pytest.raises(ToolError, match="brief.done_when"):
        manager.spawn("coder", "пиши", isolation="worktree", brief={"objective": "x"})


def test_worktree_with_brief_passes_worktree_and_goal_contains_brief(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    manager.spawn("coder", "пиши", isolation="worktree", brief=BRIEF)
    assert manager.wait_children()
    call = manager._test_calls[0]  # type: ignore[attr-defined]
    assert call["worktree"] is True
    assert "objective: исправить модуль" in call["goal"]
    assert "checks: pytest_example" in call["goal"]


def test_legacy_worktree_flag_synthesizes_minimal_brief(tmp_path: Path) -> None:
    # Старая поверхность worktree=true остаётся совместимой (новый бриф не требуется).
    manager = _manager(tmp_path)
    manager.spawn("coder", "пиши", worktree=True)
    manager.wait_children()
    assert manager._test_calls[0]["worktree"] is True  # type: ignore[attr-defined]
    assert "objective: пиши" in manager._test_calls[0]["goal"]  # type: ignore[attr-defined]


def test_worktree_degradation_requires_isolation_note(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    events: list[tuple[str, dict]] = []
    manager = _manager(tmp_path, workspace=workspace, on_child_event=lambda n, p: events.append((n, p)))
    with pytest.raises(ToolError, match="worktree_unavailable"):
        manager.spawn("coder", "пиши", isolation="worktree", brief=BRIEF)
    assert manager._test_calls == []  # type: ignore[attr-defined]

    manager.spawn("coder", "пиши", isolation="worktree", brief=BRIEF, isolation_note="git недоступен, shared")
    manager.wait_children()
    assert manager._test_calls[0].get("worktree") is None  # type: ignore[attr-defined]
    degraded = [payload for name, payload in events if name == "child_isolation_degraded"]
    assert degraded and degraded[0]["fallback"] == "shared"
    assert degraded[0]["note"] == "git недоступен, shared"


def test_empty_isolation_note_is_rejected(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    manager = _manager(tmp_path, workspace=workspace)
    with pytest.raises(ToolError, match="isolation_note"):
        manager.spawn("coder", "пиши", isolation="worktree", brief=BRIEF, isolation_note="   ")


def test_parent_conversation_id_is_validated_and_reaches_report(tmp_path: Path) -> None:
    reports: list[ChildReport] = []
    manager = _manager(tmp_path, on_background_result=reports.append)
    with pytest.raises(ToolError, match="parent_conversation_id"):
        manager.spawn("researcher", "найди", parent_conversation_id="плохой id!")
    manager.spawn("researcher", "найди", background=True, parent_conversation_id="sess_abc-123")
    manager.wait_children()
    assert reports and reports[0].parent_conversation_id == "sess_abc-123"


def test_parent_conversation_id_is_persisted_in_recipe(tmp_path: Path) -> None:
    recipes = tmp_path / "recipes"
    recipes.mkdir()
    manager = _manager(tmp_path, recipe_dir=recipes)
    manager.spawn("researcher", "найди", task_id="task-1", parent_conversation_id="sess_42")
    data = json.loads((recipes / "task-1.json").read_text(encoding="utf-8"))
    assert data["parent_conversation_id"] == "sess_42"
    assert data["isolation"] == "shared"
    assert data["target"] == "local"


def test_model_spawn_cannot_spawn_implementer(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    with pytest.raises(ToolError, match="implementer"):
        manager.spawn("implementer", "пиши", brief=BRIEF)
    with pytest.raises(ToolError, match="implementer"):
        manager.spawn("implementer", "пиши", isolation="worktree", brief=BRIEF)
    assert manager._test_calls == []  # type: ignore[attr-defined]


def test_brief_rejects_escaping_and_secret_paths() -> None:
    with pytest.raises(ToolError, match="относительным"):
        normalize_brief({**BRIEF, "files": ["../escape.py"]})
    with pytest.raises(ToolError, match="относительным"):
        normalize_brief({**BRIEF, "files": ["/etc/passwd"]})
    with pytest.raises(ToolError, match="секретный"):
        normalize_brief({**BRIEF, "files": [".env"]})
    with pytest.raises(ToolError, match="неизвестные поля"):
        normalize_brief({**BRIEF, "tokens": 100})


def test_brief_is_redacted_before_reaching_goal(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    secret = "sk-ABCDEFGHIJKLMNOPQRST123456"
    manager.spawn("coder", "пиши", isolation="worktree",
                  brief={**BRIEF, "objective": f"исправить {secret}"})
    manager.wait_children()
    call = manager._test_calls[0]  # type: ignore[attr-defined]
    assert secret not in call["goal"]
    assert "секрет вырезан" in call["goal"]
