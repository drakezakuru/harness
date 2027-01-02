"""D5 bounded child-owner binding and pending duplicate guards.

Synthetic private fixtures only: no real provider, credentials, user home or
legacy on-disk recipe is modified. Pending checkpoint task-id projection is
intentionally not implemented here (D6); this packet covers trusted recipe
ownership, owner-match-only terminal resume, and explicit live duplicate ids.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path

import pytest
from conftest import FakeBridge, FakeModel, act, make_config, make_deps

from sqwidix import children as children_module
from sqwidix.children import (
    ALWAYS,
    ChildManager,
    ChildReport,
    ROLES,
)
from sqwidix.config import parse
from sqwidix.limits import Limits
from sqwidix.loop import run_task
from sqwidix.port import ToolError
from sqwidix.session import MemorySession, Session

_WT_BRIEF = {"objective": "исправить модуль", "files": [], "done_when": ["ok"]}


def _recipe_data(
    task_id: str = "task-1",
    *,
    schema: object = 2,
    owner_session_id: object = "sess-A",
    owner_agent_id: object = "root",
    role: str = "coder",
    goal: str = "owner goal",
    status: object = "completed",
    attempts: object = 1,
    model: object = None,
    limits: object = None,
    worktree: object = False,
    isolation: object = "shared",
    brief: object = None,
    isolation_note: object = None,
    parent_conversation_id: object = "label-A",
    max_turns: object = None,
    effective_tools: object = None,
    strict_worktree: object = None,
) -> dict:
    data: dict = {
        "schema": schema,
        "kind": "subagent-recipe",
        "task_id": task_id,
        "role": role,
        "goal": goal,
        "limits": limits,
        "model": model,
        "worktree": worktree,
        "max_turns": max_turns,
        "attempts": attempts,
        "status": status,
        "summary": "",
        "partial": False,
        "stop_reason": "",
        "target": "local",
        "isolation": isolation,
        "brief": brief,
        "isolation_note": isolation_note,
        "parent_conversation_id": parent_conversation_id,
    }
    if schema == 2:
        data["owner_session_id"] = owner_session_id
        data["owner_agent_id"] = owner_agent_id
        if effective_tools is not None:
            data["effective_tools"] = effective_tools
        if strict_worktree is not None:
            data["strict_worktree"] = strict_worktree
    return data


def _write_recipe(path: Path, data: dict) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    path.chmod(0o600)
    return path.read_bytes()


def _git_workspace(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    (root / "base.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "base.txt"], cwd=root, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=T", "commit", "-qm", "init"],
        cwd=root,
        check=True,
    )


def _manager(
    tmp_path: Path,
    recipes: Path | None,
    *,
    owner_session_id: str | None = "sess-A",
    owner: str = "root",
    calls: list[dict] | None = None,
    resume_state: dict | None = None,
) -> ChildManager:
    seen = calls if calls is not None else []

    def runner(cid, role, goal, depth, rights, **kw):
        seen.append(
            {
                "cid": cid,
                "role": role,
                "goal": goal,
                "depth": depth,
                "rights": rights,
                "limits": kw.get("limits"),
                "model": kw.get("per_invocation_model"),
                "worktree": kw.get("worktree"),
                "task_id": kw.get("task_id"),
                "resume_state": kw.get("resume_state"),
                "strict_worktree": kw.get("strict_worktree"),
                "isolation_note": kw.get("isolation_note"),
            }
        )
        return ChildReport(cid, role, "готово", False, "finish", resume_state=resume_state)

    return ChildManager(
        runner,
        Limits(),
        depth=0,
        parent_rights=ROLES["lead"],
        owner=owner,
        recipe_dir=recipes,
        owner_session_id=owner_session_id,
    )


def test_owner_mismatch_blocks_resume_before_state_read_and_keeps_creator_hash(tmp_path: Path) -> None:
    recipes = tmp_path / "recipes"
    recipes.mkdir(mode=0o700)
    calls: list[dict] = []
    state = {
        "messages": [{"role": "assistant", "content": "первый итог"}],
        "step": 2,
        "protocol_errors": 0,
    }
    owner = _manager(tmp_path, recipes, owner_session_id="sess-A", calls=calls, resume_state=state)
    owner.spawn("coder", "owner goal", task_id="owner-task", parent_conversation_id="label-A")
    assert calls == []
    owner.wait_children()
    assert len(calls) == 1
    recipe_path = recipes / "owner-task.json"
    state_path = recipes / "owner-task.state.json"
    recipe_bytes = recipe_path.read_bytes()
    state_bytes = state_path.read_bytes()
    saved = json.loads(recipe_bytes)
    assert saved["schema"] == 2
    assert saved["owner_session_id"] == "sess-A" and saved["owner_agent_id"] == "root"
    assert saved["parent_conversation_id"] == "label-A" and saved["goal"] == "owner goal"
    assert saved["attempts"] == 1 and saved["status"] == "completed"
    assert state_bytes and json.loads(state_bytes)["schema"] == 1

    other_session = _manager(tmp_path, recipes, owner_session_id="sess-B", calls=calls)
    with pytest.raises(ToolError, match="child_recipe_owner_mismatch"):
        other_session.spawn(
            "coder", "goal B", task_id="owner-task", parent_conversation_id="label-B"
        )
    assert len(calls) == 1
    assert other_session._counter == 0 and other_session._pending == [] and other_session._live == set()
    assert recipe_path.read_bytes() == recipe_bytes
    assert state_path.read_bytes() == state_bytes
    unchanged = json.loads(recipe_path.read_bytes())
    assert unchanged["parent_conversation_id"] == "label-A"
    assert unchanged["goal"] == "owner goal"
    assert unchanged["attempts"] == 1

    other_agent = _manager(tmp_path, recipes, owner_session_id="sess-A", owner="root.2", calls=calls)
    with pytest.raises(ToolError, match="child_recipe_owner_mismatch"):
        other_agent.spawn("coder", "goal C", task_id="owner-task")
    assert len(calls) == 1 and other_agent._counter == 0
    assert recipe_path.read_bytes() == recipe_bytes
    assert state_path.read_bytes() == state_bytes


def test_owner_mismatch_precedes_corrupt_state_read(tmp_path: Path) -> None:
    recipes = tmp_path / "recipes"
    recipes.mkdir(mode=0o700)
    _write_recipe(recipes / "t1.json", _recipe_data("t1", status="completed"))
    state_path = recipes / "t1.state.json"
    state_path.write_text("{not-json", encoding="utf-8")
    state_path.chmod(0o600)
    before = state_path.read_bytes()
    calls: list[dict] = []
    other = _manager(tmp_path, recipes, owner_session_id="sess-B", calls=calls)
    with pytest.raises(ToolError, match="child_recipe_owner_mismatch"):
        other.spawn("coder", "new", task_id="t1")
    assert calls == [] and other._counter == 0
    assert state_path.read_bytes() == before


def test_legacy_schema1_recipe_is_owner_unknown_and_untouched(tmp_path: Path) -> None:
    for status in ("spawned", "completed", "partial", "failed", "stopped"):
        recipes = tmp_path / f"legacy-{status}" / "recipes"
        recipes.mkdir(mode=0o700, parents=True)
        path = recipes / "task-1.json"
        before = _write_recipe(
            path,
            _recipe_data("task-1", schema=1, status=status, attempts=1),
        )
        calls: list[dict] = []
        manager = _manager(tmp_path, recipes, owner_session_id="sess-A", calls=calls)
        with pytest.raises(ToolError, match="child_recipe_owner_unknown"):
            manager.spawn("coder", "new goal", task_id="task-1")
        assert calls == [] and manager._counter == 0
        assert manager._pending == [] and manager._live == set()
        assert path.read_bytes() == before
        assert not (recipes / "task-1.state.json").exists()


def test_unknown_or_bool_recipe_schema_and_missing_owner_fail_closed(tmp_path: Path) -> None:
    for label, schema_value in (("v3", 3), ("bool", True), ("str", "2"), ("float", 2.0), ("zero", 0)):
        recipes = tmp_path / label / "recipes"
        recipes.mkdir(mode=0o700, parents=True)
        path = recipes / "task-1.json"
        data = _recipe_data("task-1", status="completed")
        data["schema"] = schema_value
        before = _write_recipe(path, data)
        calls: list[dict] = []
        manager = _manager(tmp_path, recipes, owner_session_id="sess-A", calls=calls)
        with pytest.raises(ToolError, match="child_recipe_schema_unsupported"):
            manager.spawn("coder", "new", task_id="task-1")
        assert calls == [] and manager._counter == 0 and path.read_bytes() == before
        assert not (recipes / "task-1.state.json").exists()

    for label, patch in (
        ("missing-session", {"owner_session_id": None}),
        ("missing-agent", {"owner_agent_id": None}),
        ("bool-session", {"owner_session_id": True}),
        ("bad-agent", {"owner_agent_id": "bad id!"}),
    ):
        recipes = tmp_path / label / "recipes"
        recipes.mkdir(mode=0o700, parents=True)
        path = recipes / "task-1.json"
        data = _recipe_data("task-1", status="completed")
        data.update(patch)
        before = _write_recipe(path, data)
        calls: list[dict] = []
        manager = _manager(tmp_path, recipes, owner_session_id="sess-A", calls=calls)
        with pytest.raises(ToolError, match="child_recipe_owner_unknown"):
            manager.spawn("coder", "new", task_id="task-1")
        assert calls == [] and manager._counter == 0 and path.read_bytes() == before


def test_invalid_trusted_identity_is_typed_bounded_and_direct_unaffected(tmp_path: Path) -> None:
    for bad in ("", "bad id!", "x" * 200, 123, True, "../escape", "line\nbreak"):
        with pytest.raises(ToolError, match="child_recipe_owner_invalid") as exc:
            ChildManager(
                lambda *a, **k: None,  # type: ignore[arg-type]
                Limits(),
                depth=0,
                parent_rights=ROLES["lead"],
                owner_session_id=bad,  # type: ignore[arg-type]
            )
        text = str(exc.value)
        assert len(text) <= 160 and "goal" not in text and str(tmp_path) not in text

    # recipe_dir=None keeps the legacy direct path unaffected and needs no owner identity.
    direct_calls: list[dict] = []
    direct = _manager(tmp_path, None, owner_session_id=None, calls=direct_calls)
    direct.spawn("researcher", "direct goal")
    direct.wait_children()
    assert len(direct_calls) == 1
    assert direct_calls[0]["task_id"] is None

    # Existing recipe without trusted identity fails closed before reading it.
    recipes = tmp_path / "unowned" / "recipes"
    recipes.mkdir(mode=0o700, parents=True)
    path = recipes / "t1.json"
    before = _write_recipe(path, _recipe_data("t1", status="completed"))
    unowned = _manager(tmp_path, recipes, owner_session_id=None, calls=[])
    with pytest.raises(ToolError, match="child_recipe_owner_unknown"):
        unowned.spawn("coder", "new", task_id="t1")
    assert path.read_bytes() == before


def test_terminal_statuses_resume_only_for_owner_and_unknown_statuses_fail(tmp_path: Path) -> None:
    for status in ("completed", "partial", "failed", "stopped"):
        recipes = tmp_path / f"term-{status}" / "recipes"
        recipes.mkdir(mode=0o700, parents=True)
        path = recipes / "task-1.json"
        _write_recipe(
            path,
            _recipe_data("task-1", status=status, goal="saved goal", attempts=1),
        )
        calls: list[dict] = []
        manager = _manager(tmp_path, recipes, owner_session_id="sess-A", calls=calls)
        text = manager.spawn("coder", "new goal", task_id="task-1")
        assert "возобновлена" in text and "попытка 2" in text
        assert calls == []
        manager.wait_children()
        assert len(calls) == 1 and calls[0]["goal"] == "saved goal"
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert saved["attempts"] == 2 and saved["status"] == "completed"

    # A matching owner's persisted spawned recipe with no live pending child is unresolved.
    spawned_recipes = tmp_path / "spawned" / "recipes"
    spawned_recipes.mkdir(mode=0o700, parents=True)
    spawned_path = spawned_recipes / "task-1.json"
    before = _write_recipe(
        spawned_path,
        _recipe_data("task-1", status="spawned", goal="lost goal", attempts=1),
    )
    calls: list[dict] = []
    manager = _manager(tmp_path, spawned_recipes, owner_session_id="sess-A", calls=calls)
    with pytest.raises(ToolError, match="child_task_unresolved"):
        manager.spawn("coder", "new goal", task_id="task-1")
    assert calls == [] and manager._counter == 0 and manager._pending == []
    assert spawned_path.read_bytes() == before
    assert not (spawned_recipes / "task-1.state.json").exists()

    for label, status in (("running", "running"), ("unknown", "unknown"), ("bool", True), ("int", 1)):
        recipes = tmp_path / f"bad-status-{label}" / "recipes"
        recipes.mkdir(mode=0o700, parents=True)
        path = recipes / "task-1.json"
        data = _recipe_data("task-1", status=status)
        before = _write_recipe(path, data)
        calls = []
        manager = _manager(tmp_path, recipes, owner_session_id="sess-A", calls=calls)
        with pytest.raises(ToolError, match="child_recipe_schema_unsupported"):
            manager.spawn("coder", "new", task_id="task-1")
        assert calls == [] and manager._counter == 0 and path.read_bytes() == before


def test_pending_duplicate_task_id_in_same_manager_raises_without_second_runner(tmp_path: Path) -> None:
    recipes = tmp_path / "recipes"
    recipes.mkdir(mode=0o700)
    calls: list[dict] = []
    manager = _manager(tmp_path, recipes, owner_session_id="sess-A", calls=calls)
    manager.spawn("coder", "same task", task_id="dup-1")
    path = recipes / "dup-1.json"
    before = path.read_bytes()
    assert json.loads(before)["attempts"] == 1 and json.loads(before)["status"] == "spawned"
    with pytest.raises(ToolError, match="child_task_in_progress"):
        manager.spawn("coder", "same task", task_id="dup-1")
    assert calls == [] and manager._counter == 1
    assert len(manager._pending) == 1 and manager._live == {"root.1"}
    assert path.read_bytes() == before
    manager.wait_children()
    assert len(calls) == 1
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["attempts"] == 1 and saved["status"] == "completed"


def test_pending_duplicate_background_live_task_id_raises(tmp_path: Path) -> None:
    recipes = tmp_path / "recipes"
    recipes.mkdir(mode=0o700)
    started = threading.Event()
    gate = threading.Event()
    calls: list[str] = []

    def runner(cid, role, goal, depth, rights, **kw):
        calls.append(cid)
        started.set()
        assert gate.wait(timeout=5)
        return ChildReport(cid, role, "готово", False, "finish")

    manager = ChildManager(
        runner,
        Limits(),
        depth=0,
        parent_rights=ROLES["lead"],
        owner="root",
        recipe_dir=recipes,
        owner_session_id="sess-A",
    )
    manager.spawn("researcher", "bg task", background=True, task_id="bg-1")
    assert started.wait(timeout=5)
    with pytest.raises(ToolError, match="child_task_in_progress"):
        manager.spawn("researcher", "bg task", background=True, task_id="bg-1")
    gate.set()
    manager.wait_children()
    assert len(calls) == 1


def test_same_goal_text_or_distinct_task_ids_are_not_deduplicated(tmp_path: Path) -> None:
    recipes = tmp_path / "recipes"
    recipes.mkdir(mode=0o700)
    calls: list[dict] = []
    manager = _manager(tmp_path, recipes, owner_session_id="sess-A", calls=calls)
    manager.spawn("researcher", "same goal text")
    manager.spawn("researcher", "same goal text")
    assert manager._counter == 2 and len(manager._pending) == 2
    manager.wait_children()
    assert len(calls) == 2

    calls2: list[dict] = []
    distinct = _manager(tmp_path, recipes, owner_session_id="sess-A", calls=calls2)
    distinct.spawn("researcher", "same goal text", task_id="task-a")
    distinct.spawn("researcher", "same goal text", task_id="task-b")
    distinct.spawn("researcher", "same goal text")
    assert distinct._counter == 3 and len(distinct._pending) == 3
    distinct.wait_children()
    assert len(calls2) == 3
    assert sorted((call["task_id"] for call in calls2), key=lambda x: "" if x is None else x) == [
        None,
        "task-a",
        "task-b",
    ]


def test_same_owner_terminal_resume_is_authoritative_and_cannot_escalate_rights(tmp_path: Path) -> None:
    recipes = tmp_path / "recipes"
    recipes.mkdir(mode=0o700)
    calls: list[dict] = []
    state = {
        "messages": [{"role": "assistant", "content": "промежуточный шаг"}],
        "step": 2,
        "protocol_errors": 0,
    }
    owner = _manager(tmp_path, recipes, owner_session_id="sess-A", calls=calls, resume_state=state)
    owner.spawn(
        "coder",
        "owner goal A",
        task_id="keep-1",
        parent_conversation_id="label-A",
        model="model-A",
        limits=Limits(steps=3, seconds=10.0, cycles=2),
        isolation="worktree",
        brief=_WT_BRIEF,
        requested_tools=["read", "edit"],
    )
    owner.wait_children()
    path = recipes / "keep-1.json"
    first = json.loads(path.read_text(encoding="utf-8"))
    assert first["schema"] == 2 and first["owner_session_id"] == "sess-A"
    assert first["attempts"] == 1 and first["status"] == "completed"
    assert first["strict_worktree"] is True and first["worktree"] is True
    assert "objective: исправить модуль" in first["goal"]
    assert "write" not in first["effective_tools"]
    assert set(first["effective_tools"]) >= ALWAYS

    resumed_calls: list[dict] = []
    same_owner = _manager(
        tmp_path, recipes, owner_session_id="sess-A", calls=resumed_calls, resume_state=state
    )
    text = same_owner.spawn(
        "coder",
        "new goal B",
        task_id="keep-1",
        parent_conversation_id="label-B",
        model="model-B",
        limits=Limits(steps=9, seconds=999.0, cycles=9),
        brief={"objective": "новый бриф", "files": [], "done_when": ["x"]},
        isolation="shared",
        requested_tools=["write"],
    )
    assert "возобновлена" in text and "попытка 2" in text
    same_owner.wait_children()
    call = resumed_calls[0]
    assert call["task_id"] == "keep-1"
    assert call["goal"] == first["goal"]
    assert "new goal B" not in call["goal"] and "новый бриф" not in call["goal"]
    assert call["limits"].steps == 3 and call["limits"].seconds == 10.0 and call["limits"].cycles == 2
    assert call["model"] == "model-A"
    assert call["worktree"] is True and call["strict_worktree"] is True
    assert isinstance(call["resume_state"], dict) and call["resume_state"]["step"] == 2
    assert "write" not in call["rights"] and set(call["rights"]) >= ALWAYS
    second = json.loads(path.read_text(encoding="utf-8"))
    assert second["attempts"] == 2 and second["status"] == "completed"
    assert second["parent_conversation_id"] == "label-A"
    assert second["goal"] == first["goal"]
    assert second["model"] == "model-A" and second["limits"] == first["limits"]
    assert second["owner_session_id"] == "sess-A" and second["owner_agent_id"] == "root"

    # A later owner-matched call that asks for a wider tool is intersected with saved rights.
    third_calls: list[dict] = []
    third_owner = _manager(tmp_path, recipes, owner_session_id="sess-A", calls=third_calls)
    third_owner.spawn("coder", "new goal C", task_id="keep-1", requested_tools=["write"])
    third_owner.wait_children()
    assert third_calls and "write" not in third_calls[0]["rights"]
    assert set(third_calls[0]["rights"]) >= ALWAYS
    final = json.loads(path.read_text(encoding="utf-8"))
    assert final["attempts"] == 3 and final["goal"] == first["goal"]


def test_strict_recipe_rollback_and_loop_run_task_owner_fields(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    ws = Path(cfg.workspace.root)
    _git_workspace(ws)
    sid = "s-owner-flow-wt"
    recipes = Path(cfg.session.dir) / sid / "subagents"

    def script(messages):
        if "ролью coder" in messages[0]["content"]:
            if not any("записано" in m["content"] for m in messages):
                return act("write", path="owner_isolated.txt", content="изолировано\n")
            return act("finish", summary="записал")
        n = sum(m["role"] == "assistant" for m in messages)
        if n == 0:
            return act(
                "spawn",
                role="coder",
                goal="пиши",
                isolation="worktree",
                brief=_WT_BRIEF,
                task_id="owner-wt",
                parent_conversation_id="model-label-A",
            )
        if n == 1:
            return act("wait_children")
        return act("finish", summary="итог")

    deps, _ = make_deps(FakeModel(script), FakeBridge())
    report = run_task(cfg, deps, "wt", sid)
    assert report.stop_reason == "finish" and report.summary == "итог"
    assert not (ws / "owner_isolated.txt").exists()
    steps = [
        json.loads(line)
        for line in (Path(cfg.session.dir) / sid / "session.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert any(row.get("agent") == "root.1" and row.get("tool") == "write" and row.get("ok") for row in steps)
    assert not any(
        row.get("kind") in {"child_worktree_failed", "child_isolation_failed", "child_isolation_degraded"}
        for row in steps
    )
    recipe_path = recipes / "owner-wt.json"
    assert recipe_path.is_file() and (recipe_path.stat().st_mode & 0o777) == 0o600
    recipe = json.loads(recipe_path.read_text(encoding="utf-8"))
    assert recipe["schema"] == 2
    assert recipe["owner_session_id"] == sid and recipe["owner_agent_id"] == "root"
    assert recipe["parent_conversation_id"] == "model-label-A"
    assert recipe["status"] == "completed" and recipe["attempts"] == 1
    assert recipe["worktree"] is True and recipe["strict_worktree"] is True
    assert "objective: исправить модуль" in recipe["goal"]

    # Strict degradation still requires a durable sink; rollback leaves no recipe/allocation.
    workspace = tmp_path / "non-git-ws"
    workspace.mkdir()
    failing_calls: list[str] = []
    manager = ChildManager(
        lambda *a, **k: failing_calls.append("called"),  # type: ignore[arg-type]
        Limits(),
        depth=0,
        parent_rights=ROLES["lead"],
        owner="root",
        recipe_dir=tmp_path / "rollback-recipes",
        owner_session_id="sess-A",
        workspace=workspace,
        on_child_event=lambda name, payload: (_ for _ in ()).throw(RuntimeError("sink down")),
    )
    with pytest.raises(ToolError, match="worktree_unavailable"):
        manager.spawn(
            "coder",
            "пиши",
            isolation="worktree",
            brief=_WT_BRIEF,
            isolation_note="нужен shared",
            task_id="rollback-task",
        )
    assert failing_calls == [] and manager._counter == 0 and manager._live == set()
    assert not (tmp_path / "rollback-recipes" / "rollback-task.json").exists()


def test_memory_session_ephemeral_has_no_recipe_store(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True)
    sid = "s-ephemeral-owner"

    def script(messages):
        if "ролью researcher" in messages[0]["content"]:
            return act("finish", summary="ok")
        n = sum(m["role"] == "assistant" for m in messages)
        if n == 0:
            return act("spawn", role="researcher", goal="read only", task_id="eph-task")
        if n == 1:
            return act("wait_children")
        return act("finish", summary="done")

    deps, _ = make_deps(FakeModel(script), FakeBridge(), session_factory=MemorySession, ephemeral=True)
    report = run_task(cfg, deps, "eph", sid)
    assert report.stop_reason == "finish" and report.summary == "done"
    assert not (Path(cfg.session.dir) / sid).exists()


def test_unowned_direct_recipe_spawn_writes_no_owner_binding_and_fails_closed_on_reload(tmp_path: Path) -> None:
    # Direct constructor compatibility: a fresh unowned recipe save must not invent owner ids.
    recipes = tmp_path / "recipes"
    recipes.mkdir(mode=0o700)
    calls: list[dict] = []
    direct = _manager(tmp_path, recipes, owner_session_id=None, calls=calls)
    direct.spawn("researcher", "direct goal", task_id="direct-1", parent_conversation_id="label-D")
    path = recipes / "direct-1.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "owner_session_id" not in saved and "owner_agent_id" not in saved
    assert saved["parent_conversation_id"] == "label-D"
    direct.wait_children()
    assert len(calls) == 1
    before = path.read_bytes()
    owner = _manager(tmp_path, recipes, owner_session_id="sess-A", calls=[])
    with pytest.raises(ToolError, match="child_recipe_owner_unknown"):
        owner.spawn("researcher", "new", task_id="direct-1")
    assert path.read_bytes() == before


def test_real_session_id_not_parent_metadata_is_stored_as_owner(tmp_path: Path) -> None:
    base = tmp_path / "sessions"
    session_a = Session(base, "sess-real-A").create()
    recipes = session_a.dir / "subagents"
    recipes.mkdir(mode=0o700, parents=True)
    calls: list[dict] = []
    manager = _manager(tmp_path, recipes, owner_session_id=session_a.id, calls=calls)
    manager.spawn(
        "researcher",
        "owner goal",
        task_id="real-1",
        parent_conversation_id="model-supplied-label",
    )
    path = recipes / "real-1.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["owner_session_id"] == session_a.id
    assert saved["owner_session_id"] != saved["parent_conversation_id"]
    assert saved["parent_conversation_id"] == "model-supplied-label"
    manager.wait_children()
    other = _manager(tmp_path, recipes, owner_session_id="sess-real-B", calls=calls)
    with pytest.raises(ToolError, match="child_recipe_owner_mismatch"):
        other.spawn("researcher", "other", task_id="real-1")
    assert len(calls) == 1


# --- W1: spawn allocation and recipe rollback --------------------------------------------

def _assert_no_spawn_allocation(manager: ChildManager, initial_state: dict, calls: list) -> None:
    assert calls == []
    assert manager._counter == 0 and manager._spawn_attempts == 0 and manager._spawns_since_wait == 0
    assert manager._pending == [] and manager._live == set() and manager._background_threads == {}
    assert manager._results == {}
    for mapping in (manager._child_limits, manager._child_models, manager._child_worktrees,
                    manager._child_tasks, manager._child_resume, manager._child_recipes,
                    manager._child_spawn, manager._child_rights, manager._child_mcp):
        assert mapping == {}
    assert manager.state() == initial_state
    assert manager.child_status("root.1")["state"] == "unknown"
    assert manager.wait_children() == "детей нет"
    assert calls == []


@pytest.mark.parametrize("tamper", ["mode0644", "hardlink"])
def test_spawn_refuses_unsafe_private_recipe_source_before_allocation(
        tmp_path: Path, tamper: str) -> None:
    recipes = tmp_path / "recipes"
    recipes.mkdir(mode=0o700)
    recipe_path = recipes / "unsafe-1.json"
    old_bytes = _write_recipe(
        recipe_path,
        _recipe_data("unsafe-1", status="completed", goal="old goal", attempts=1),
    )
    calls: list[dict] = []
    manager = _manager(tmp_path, recipes, owner_session_id="sess-A", calls=calls)
    initial_state = manager.state()
    if tamper == "mode0644":
        recipe_path.chmod(0o644)
    else:
        os.link(recipe_path, recipes / "alias.json")
    with pytest.raises(ToolError, match="child_recipe_path_invalid"):
        manager.spawn("coder", "new goal", task_id="unsafe-1")
    _assert_no_spawn_allocation(manager, initial_state, calls)
    assert recipe_path.read_bytes() == old_bytes
    assert not (recipes / "unsafe-1.state.json").exists()
    if tamper == "mode0644":
        assert (recipe_path.stat().st_mode & 0o777) == 0o644
    else:
        assert recipe_path.stat().st_nlink == 2
        assert (recipes / "alias.json").read_bytes() == old_bytes


def test_spawn_save_failure_before_replace_rolls_back_and_keeps_store(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recipes = tmp_path / "recipes"
    recipes.mkdir(mode=0o700)
    unrelated = recipes / "unrelated.json"
    unrelated.write_bytes(b'{"unrelated": true}\n')
    unrelated.chmod(0o600)
    unrelated_before = unrelated.read_bytes()
    calls: list[dict] = []
    manager = _manager(tmp_path, recipes, owner_session_id="sess-A", calls=calls)
    initial_state = manager.state()
    original_save = manager._save_recipe
    failures = {"remaining": 1}

    def fail_before_replace(*args, **kwargs):
        if failures["remaining"]:
            failures["remaining"] -= 1
            raise ToolError("save failed before replace")
        return original_save(*args, **kwargs)

    monkeypatch.setattr(manager, "_save_recipe", fail_before_replace)
    with pytest.raises(ToolError, match="save failed before replace"):
        manager.spawn(
            "coder", "target goal", task_id="save-fail-new",
            requested_tools=["edit"], limits=Limits(steps=2, seconds=5.0, cycles=1),
        )
    _assert_no_spawn_allocation(manager, initial_state, calls)
    assert not (recipes / "save-fail-new.json").exists()
    assert not (recipes / "save-fail-new.state.json").exists()
    assert unrelated.read_bytes() == unrelated_before
    assert (recipes.stat().st_mode & 0o777) == 0o700
    assert (unrelated.stat().st_mode & 0o777) == 0o600

    restored = _manager(tmp_path, recipes, owner_session_id="sess-A", calls=[])
    restored.restore(manager.state())
    assert restored.state() == initial_state and restored._pending == [] and restored._live == set()
    manager.spawn("coder", "target goal", task_id="save-fail-new", requested_tools=["edit"])
    assert manager._counter == 1 and [item[0] for item in manager._pending] == ["root.1"]
    out = manager.wait_children()
    assert "root.1" in out and len(calls) == 1
    assert json.loads((recipes / "save-fail-new.json").read_text(encoding="utf-8"))["status"] == "completed"


def test_spawn_save_failure_after_replace_restores_preexisting_recipe_and_state_bytes(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recipes = tmp_path / "recipes"
    recipes.mkdir(mode=0o700)
    recipe_path = recipes / "resume-fail.json"
    old_recipe = _write_recipe(
        recipe_path,
        _recipe_data(
            "resume-fail", status="completed", goal="old goal", attempts=1, parent_conversation_id="label-old",
        ),
    )
    state_path = recipes / "resume-fail.state.json"
    state_path.write_text(json.dumps({
        "schema": 1, "kind": "subagent-state",
        "messages": [{"role": "assistant", "content": "old answer"}],
        "step": 2, "protocol_errors": 0,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    state_path.chmod(0o600)
    old_state = state_path.read_bytes()
    old_state_ino = state_path.stat().st_ino
    unrelated = recipes / "other-owner.json"
    unrelated.write_bytes(b"other owner data\n")
    unrelated.chmod(0o600)
    unrelated_before = unrelated.read_bytes()
    calls: list[dict] = []
    manager = _manager(tmp_path, recipes, owner_session_id="sess-A", calls=calls)
    initial_state = manager.state()
    real_write_text = children_module.atomic_write_text

    def write_then_fail(path, text, **kwargs):
        real_write_text(path, text, **kwargs)
        raise ToolError("save failed after replace")

    monkeypatch.setattr(children_module, "atomic_write_text", write_then_fail)
    with pytest.raises(ToolError, match="save failed after replace"):
        manager.spawn(
            "coder", "new goal", task_id="resume-fail", model="model-new",
            parent_conversation_id="label-new", requested_tools=["write"],
        )
    _assert_no_spawn_allocation(manager, initial_state, calls)
    assert recipe_path.read_bytes() == old_recipe
    assert (recipe_path.stat().st_mode & 0o777) == 0o600
    assert recipe_path.stat().st_uid == os.geteuid()
    assert state_path.read_bytes() == old_state
    assert state_path.stat().st_ino == old_state_ino
    assert (state_path.stat().st_mode & 0o777) == 0o600
    assert unrelated.read_bytes() == unrelated_before
    assert (recipes.stat().st_mode & 0o777) == 0o700


@pytest.mark.parametrize("owner_session_id", [None, "sess-A"])
def test_background_start_failure_rolls_back_new_recipe_and_allocation(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner_session_id: str | None) -> None:
    recipes = tmp_path / "recipes"
    recipes.mkdir(mode=0o700)
    unrelated = recipes / "other.json"
    unrelated.write_bytes(b"keep\n")
    unrelated.chmod(0o600)
    unrelated_before = unrelated.read_bytes()
    calls: list[str] = []

    def runner(cid, role, goal, depth, rights, **kw):
        calls.append(cid)
        return ChildReport(cid, role, "ok", False, "finish")

    manager = ChildManager(
        runner, Limits(), depth=0, parent_rights=ROLES["lead"], owner="root",
        recipe_dir=recipes, owner_session_id=owner_session_id,
    )
    initial_state = manager.state()

    real_thread = threading.Thread

    class FailingStartThread(real_thread):
        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(children_module.threading, "Thread", FailingStartThread)
    try:
        with pytest.raises(RuntimeError, match="can't start new thread"):
            manager.spawn(
                "researcher", "background target", background=True, task_id="bg-fail-new",
                parent_conversation_id="label-bg",
            )
    finally:
        children_module.threading.Thread = real_thread
    _assert_no_spawn_allocation(manager, initial_state, calls)
    assert not (recipes / "bg-fail-new.json").exists()
    assert not (recipes / "bg-fail-new.state.json").exists()
    assert unrelated.read_bytes() == unrelated_before
    manager.spawn("researcher", "retry", task_id="bg-fail-new")
    assert manager._counter == 1 and [item[0] for item in manager._pending] == ["root.1"]
    manager.wait_children()
    assert calls == ["root.1"]


def test_background_start_failure_restores_preexisting_recipe_bytes(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recipes = tmp_path / "recipes"
    recipes.mkdir(mode=0o700)
    recipe_path = recipes / "bg-resume.json"
    old_recipe = _write_recipe(
        recipe_path,
        _recipe_data("bg-resume", role="researcher", status="completed", goal="old research", attempts=1),
    )
    state_path = recipes / "bg-resume.state.json"
    old_state = (b'{"schema": 1, "kind": "subagent-state", "messages": [], '
                 b'"step": 0, "protocol_errors": 0}\n')
    state_path.write_bytes(old_state)
    state_path.chmod(0o600)
    calls: list[str] = []

    def runner(cid, role, goal, depth, rights, **kw):
        calls.append(cid)
        return ChildReport(cid, role, "ok", False, "finish")

    manager = ChildManager(
        runner, Limits(), depth=0, parent_rights=ROLES["lead"], owner="root",
        recipe_dir=recipes, owner_session_id="sess-A",
    )
    initial_state = manager.state()

    real_thread = threading.Thread

    class FailingStartThread(real_thread):
        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(children_module.threading, "Thread", FailingStartThread)
    try:
        with pytest.raises(RuntimeError, match="can't start new thread"):
            manager.spawn("researcher", "new research", background=True, task_id="bg-resume")
    finally:
        children_module.threading.Thread = real_thread
    _assert_no_spawn_allocation(manager, initial_state, calls)
    assert recipe_path.read_bytes() == old_recipe
    assert (recipe_path.stat().st_mode & 0o777) == 0o600
    assert state_path.read_bytes() == old_state


def test_save_failure_rollback_keeps_existing_pending_child_intact(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recipes = tmp_path / "recipes"
    recipes.mkdir(mode=0o700)
    calls: list[str] = []

    def runner(cid, role, goal, depth, rights, **kw):
        calls.append(cid)
        return ChildReport(cid, role, "ok", False, "finish")

    manager = ChildManager(
        runner, Limits(), depth=0, parent_rights=ROLES["lead"], owner="root",
        recipe_dir=recipes, owner_session_id="sess-A",
    )
    manager.spawn("researcher", "keep task", task_id="keep-1")
    assert manager._counter == 1 and [item[0] for item in manager._pending] == ["root.1"]
    keep_recipe = (recipes / "keep-1.json").read_bytes()
    keep_state = manager.state()
    original_save = manager._save_recipe

    def fail_second(*args, **kwargs):
        if kwargs.get("status") == "spawned":
            raise ToolError("second spawn save failed")
        return original_save(*args, **kwargs)

    monkeypatch.setattr(manager, "_save_recipe", fail_second)
    with pytest.raises(ToolError, match="second spawn save failed"):
        manager.spawn("researcher", "fail task", task_id="fail-1")
    assert manager._counter == 1
    assert [item[0] for item in manager._pending] == ["root.1"]
    assert manager._live == {"root.1"}
    assert manager._child_tasks == {"root.1": "keep-1"}
    assert not (recipes / "fail-1.json").exists()
    assert (recipes / "keep-1.json").read_bytes() == keep_recipe
    assert manager.state() == keep_state
    manager.wait_children()
    assert calls == ["root.1"]


# --- W1 review corrections: relative recipe dir, concurrent data, read-only snapshot fence ---

def test_relative_recipe_dir_existing_spawn_failure_restores_old_private_bytes(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    sessions = tmp_path / "sessions"
    sessions.mkdir(mode=0o700)
    session_dir = sessions / "rel-sess"
    session_dir.mkdir(mode=0o700)
    recipes = Path("./sessions/rel-sess/subagents")
    recipes.mkdir(mode=0o700)
    assert os.path.abspath(recipes) == str(tmp_path / "sessions" / "rel-sess" / "subagents")
    recipe_path = recipes / "rel-task.json"
    old_recipe = _write_recipe(
        recipe_path,
        _recipe_data(
            "rel-task", status="completed", goal="old relative goal", attempts=1,
            parent_conversation_id="label-relative",
        ),
    )
    state_path = recipes / "rel-task.state.json"
    old_state = (b'{"schema": 1, "kind": "subagent-state", "messages": [], '
                 b'"step": 0, "protocol_errors": 0}\n')
    state_path.write_bytes(old_state)
    state_path.chmod(0o600)
    unrelated = recipes / "unrelated.json"
    unrelated.write_bytes(b"unrelated\n")
    unrelated.chmod(0o600)
    calls: list[dict] = []
    manager = _manager(tmp_path, recipes, owner_session_id="sess-A", calls=calls)
    initial_state = manager.state()
    real_write_text = children_module.atomic_write_text

    def write_then_fail(path, text, **kwargs):
        real_write_text(path, text, **kwargs)
        raise ToolError("relative post-replace failure")

    monkeypatch.setattr(children_module, "atomic_write_text", write_then_fail)
    with pytest.raises(ToolError, match="relative post-replace failure"):
        manager.spawn("coder", "new relative goal", task_id="rel-task")
    _assert_no_spawn_allocation(manager, initial_state, calls)
    assert recipe_path.read_bytes() == old_recipe
    restored = json.loads(recipe_path.read_text(encoding="utf-8"))
    assert restored["status"] == "completed" and restored["attempts"] == 1
    assert restored["goal"] == "old relative goal"
    assert restored["parent_conversation_id"] == "label-relative"
    assert (recipe_path.stat().st_mode & 0o777) == 0o600
    assert state_path.read_bytes() == old_state
    assert (state_path.stat().st_mode & 0o777) == 0o600
    assert unrelated.read_bytes() == b"unrelated\n"
    assert (recipes.stat().st_mode & 0o777) == 0o700
    assert sorted(path.name for path in recipes.iterdir()) == [
        "rel-task.json", "rel-task.state.json", "unrelated.json",
    ]


def test_relative_recipe_dir_new_recipe_created_private_and_removed_on_thread_failure(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    recipes = Path("./sessions/rel-new/subagents")
    assert not recipes.exists()
    calls: list[dict] = []
    manager = _manager(tmp_path, recipes, owner_session_id="sess-A", calls=calls)
    initial_state = manager.state()
    real_thread = threading.Thread

    class FailingStartThread(real_thread):
        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(children_module.threading, "Thread", FailingStartThread)
    try:
        with pytest.raises(RuntimeError, match="can't start new thread"):
            manager.spawn("researcher", "relative bg goal", background=True, task_id="rel-bg")
    finally:
        children_module.threading.Thread = real_thread
    _assert_no_spawn_allocation(manager, initial_state, calls)
    assert recipes.is_dir() and (recipes.stat().st_mode & 0o777) == 0o700
    assert not (recipes / "rel-bg.json").exists()
    assert not (recipes / "rel-bg.state.json").exists()
    assert sorted(path.name for path in recipes.iterdir()) == []
    assert not (recipes / "sessions").exists() and not (recipes / "subagents").exists()


def test_run_task_relative_session_config_restores_recipe_after_post_replace_failure(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    ws = tmp_path / "work"
    ws.mkdir()
    sessions = tmp_path / "sessions"
    sessions.mkdir(mode=0o700)
    sid = "s-rel-config"
    session_dir = sessions / sid
    session_dir.mkdir(mode=0o700)
    recipes = Path("./sessions") / sid / "subagents"
    recipes.mkdir(mode=0o700)
    recipe_path = recipes / "cfg-rel.json"
    old_recipe = _write_recipe(
        recipe_path,
        _recipe_data(
            "cfg-rel", status="completed", owner_session_id=sid, goal="old config goal", attempts=1,
        ),
    )
    state_path = recipes / "cfg-rel.state.json"
    old_state = (b'{"schema": 1, "kind": "subagent-state", "messages": [], '
                 b'"step": 0, "protocol_errors": 0}\n')
    state_path.write_bytes(old_state)
    state_path.chmod(0o600)
    cfg = parse({"workspace": {"root": str(ws)}, "session": {"dir": "./sessions"}})
    assert not Path(cfg.session.dir).is_absolute()

    def script(messages):
        if "ролью coder" in messages[0]["content"]:
            return act("write", path="called_child.txt", content="must not run\n")
        assistant_turns = sum(message["role"] == "assistant" for message in messages)
        if assistant_turns == 0:
            return act("spawn", role="coder", goal="new config goal", task_id="cfg-rel")
        if assistant_turns == 1:
            return act("wait_children")
        return act("finish", summary="relative config done")

    deps, _ = make_deps(FakeModel(script), FakeBridge())
    real_write_text = children_module.atomic_write_text
    failed = {"done": False}

    def write_then_fail(path, text, **kwargs):
        real_write_text(path, text, **kwargs)
        if not failed["done"] and Path(path).name == "cfg-rel.json":
            failed["done"] = True
            raise ToolError("relative config post-replace failure")

    monkeypatch.setattr(children_module, "atomic_write_text", write_then_fail)
    report = run_task(cfg, deps, "relative config task", sid)
    assert failed["done"] is True
    assert report.stop_reason == "finish" and report.summary == "relative config done"
    assert not (ws / "called_child.txt").exists()
    assert recipe_path.read_bytes() == old_recipe
    restored = json.loads(recipe_path.read_text(encoding="utf-8"))
    assert restored["status"] == "completed" and restored["attempts"] == 1
    assert restored["owner_session_id"] == sid and restored["owner_agent_id"] == "root"
    assert (recipe_path.stat().st_mode & 0o777) == 0o600
    assert state_path.read_bytes() == old_state
    steps = [json.loads(line) for line in (session_dir / "session.jsonl").read_text(encoding="utf-8").splitlines()]
    spawn_errors = [row for row in steps if row.get("tool") == "spawn" and row.get("ok") is False]
    assert spawn_errors and "relative config post-replace failure" in spawn_errors[0]["error"]
    assert not any(row.get("agent") == "root.1" for row in steps)


def test_post_replace_failure_preserves_concurrently_updated_private_recipe(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recipes = tmp_path / "recipes"
    recipes.mkdir(mode=0o700)
    recipe_path = recipes / "concurrent-1.json"
    old_recipe = _write_recipe(
        recipe_path,
        _recipe_data("concurrent-1", status="completed", goal="old goal", attempts=1),
    )
    state_path = recipes / "concurrent-1.state.json"
    old_state = (b'{"schema": 1, "kind": "subagent-state", "messages": [], '
                 b'"step": 0, "protocol_errors": 0}\n')
    state_path.write_bytes(old_state)
    state_path.chmod(0o600)
    unrelated = recipes / "other.json"
    unrelated.write_bytes(b"keep other\n")
    unrelated.chmod(0o600)
    replacement = b'{"other":"concurrently updated private data"}\n'
    calls: list[dict] = []
    manager = _manager(tmp_path, recipes, owner_session_id="sess-A", calls=calls)
    initial_state = manager.state()
    real_write_text = children_module.atomic_write_text

    def write_then_concurrent_replace(path, text, **kwargs):
        real_write_text(path, text, **kwargs)
        target = Path(path)
        assert target.read_bytes() != old_recipe
        target.write_bytes(replacement)
        target.chmod(0o600)
        raise ToolError("post-replace failure with concurrent update")

    monkeypatch.setattr(children_module, "atomic_write_text", write_then_concurrent_replace)
    with pytest.raises(ToolError, match="post-replace failure with concurrent update"):
        manager.spawn("coder", "new goal", task_id="concurrent-1")
    _assert_no_spawn_allocation(manager, initial_state, calls)
    assert recipe_path.read_bytes() == replacement
    assert (recipe_path.stat().st_mode & 0o777) == 0o600
    assert state_path.read_bytes() == old_state
    assert unrelated.read_bytes() == b"keep other\n"
    assert (recipes.stat().st_mode & 0o777) == 0o700


def test_new_recipe_post_replace_failure_preserves_concurrently_created_file(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recipes = tmp_path / "recipes"
    recipes.mkdir(mode=0o700)
    replacement = b'{"other":"concurrently updated private data"}\n'
    calls: list[dict] = []
    manager = _manager(tmp_path, recipes, owner_session_id="sess-A", calls=calls)
    initial_state = manager.state()
    recipe_path = recipes / "new-concurrent.json"
    real_write_text = children_module.atomic_write_text

    def write_then_concurrent_replace(path, text, **kwargs):
        real_write_text(path, text, **kwargs)
        target = Path(path)
        attempt = target.read_bytes()
        assert attempt != replacement
        target.write_bytes(replacement)
        target.chmod(0o600)
        raise ToolError("new recipe post-replace failure with concurrent update")

    monkeypatch.setattr(children_module, "atomic_write_text", write_then_concurrent_replace)
    with pytest.raises(ToolError, match="new recipe post-replace failure with concurrent update"):
        manager.spawn("coder", "new goal", task_id="new-concurrent")
    _assert_no_spawn_allocation(manager, initial_state, calls)
    assert recipe_path.read_bytes() == replacement
    assert (recipe_path.stat().st_mode & 0o777) == 0o600
    assert not (recipes / "new-concurrent.state.json").exists()


@pytest.mark.parametrize(
    ("dir_mode", "file_mode"),
    [(0o755, 0o644), (0o755, 0o600), (0o700, 0o644)],
)
def test_snapshot_fence_refuses_nonprivate_sources_without_chmod_or_allocation(
        tmp_path: Path, dir_mode: int, file_mode: int) -> None:
    recipes = tmp_path / "recipes"
    recipes.mkdir(mode=0o700)
    recipe_path = recipes / "private-fence.json"
    old_recipe = _write_recipe(
        recipe_path,
        _recipe_data("private-fence", status="completed", goal="old fenced goal", attempts=1),
    )
    state_path = recipes / "private-fence.state.json"
    old_state = (b'{"schema": 1, "kind": "subagent-state", "messages": [], '
                 b'"step": 0, "protocol_errors": 0}\n')
    state_path.write_bytes(old_state)
    state_path.chmod(0o600)
    recipe_path.chmod(file_mode)
    recipes.chmod(dir_mode)
    calls: list[str] = []
    events: list[tuple[str, dict]] = []

    def runner(cid, role, goal, depth, rights, **kw):
        calls.append(cid)
        return ChildReport(cid, role, "ok", False, "finish")

    manager = ChildManager(
        runner, Limits(), depth=0, parent_rights=ROLES["lead"], owner="root",
        recipe_dir=recipes, owner_session_id="sess-A",
        on_child_event=lambda name, payload: events.append((name, payload)),
    )
    initial_state = manager.state()
    with pytest.raises(ToolError, match="^child_recipe_path_invalid"):
        manager.spawn("coder", "new goal", task_id="private-fence")
    assert (recipes.stat().st_mode & 0o777) == dir_mode
    assert (recipe_path.stat().st_mode & 0o777) == file_mode
    assert recipe_path.read_bytes() == old_recipe
    assert state_path.read_bytes() == old_state
    assert (state_path.stat().st_mode & 0o777) == 0o600
    assert events == []
    _assert_no_spawn_allocation(manager, initial_state, calls)
    assert manager.state() == initial_state


def test_new_recipe_path_in_broad_existing_dir_saves_private_without_snapshot_chmod(
        tmp_path: Path) -> None:
    recipes = tmp_path / "recipes"
    recipes.mkdir(mode=0o700)
    recipes.chmod(0o755)
    calls: list[str] = []
    events: list[tuple[str, dict]] = []

    def runner(cid, role, goal, depth, rights, **kw):
        calls.append(cid)
        return ChildReport(cid, role, "ok", False, "finish")

    manager = ChildManager(
        runner, Limits(), depth=0, parent_rights=ROLES["lead"], owner="root",
        recipe_dir=recipes, owner_session_id="sess-A",
        on_child_event=lambda name, payload: events.append((name, payload)),
    )
    # The snapshot fence is read-only: no recipe source exists yet, so it must
    # return empty without repairing the directory or allocating a child.
    assert manager._snapshot_recipe_source("empty-dir-task") == (False, None)
    assert (recipes.stat().st_mode & 0o777) == 0o755
    assert sorted(path.name for path in recipes.iterdir()) == []
    assert manager._counter == 0 and manager._live == set()
    assert calls == [] and events == []

    # The normal save for a new path still creates private 0700/0600 as before.
    text = manager.spawn(
        "coder", "new goal", task_id="empty-dir-task", parent_conversation_id="label-broad",
    )
    assert "root.1" in text
    assert (recipes.stat().st_mode & 0o777) == 0o700
    recipe_path = recipes / "empty-dir-task.json"
    assert recipe_path.is_file() and (recipe_path.stat().st_mode & 0o777) == 0o600
    saved = json.loads(recipe_path.read_text(encoding="utf-8"))
    assert saved["status"] == "spawned" and saved["parent_conversation_id"] == "label-broad"
    assert [name for name, _ in events] == ["delegation_decision"]
    assert events[0][1]["child_id"] == "root.1" and events[0][1]["state"] == "accepted_not_started"
    assert calls == []
    manager.wait_children()
    assert calls == ["root.1"]


def test_post_replace_rollback_restore_failure_preserves_original_typed_error(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recipes = tmp_path / "recipes"
    recipes.mkdir(mode=0o700)
    recipe_path = recipes / "restore-fail.json"
    old_recipe = _write_recipe(
        recipe_path,
        _recipe_data("restore-fail", status="completed", goal="old goal", attempts=1),
    )
    calls: list[dict] = []
    manager = _manager(tmp_path, recipes, owner_session_id="sess-A", calls=calls)
    initial_state = manager.state()
    real_write_text = children_module.atomic_write_text

    def write_then_fail(path, text, **kwargs):
        real_write_text(path, text, **kwargs)
        raise ToolError("original post-replace failure")

    def failing_restore(*args, **kwargs):
        raise ToolError("rollback write failure")

    monkeypatch.setattr(children_module, "atomic_write_text", write_then_fail)
    monkeypatch.setattr(children_module, "atomic_write_bytes", failing_restore)
    with pytest.raises(ToolError, match="^original post-replace failure$") as exc:
        manager.spawn("coder", "new goal", task_id="restore-fail")
    assert type(exc.value) is ToolError
    _assert_no_spawn_allocation(manager, initial_state, calls)
    attempt_artifact = json.loads(recipe_path.read_bytes())
    assert attempt_artifact["status"] == "spawned" and attempt_artifact["attempts"] == 2
    assert (recipe_path.stat().st_mode & 0o777) == 0o600
    assert (recipe_path.stat().st_uid == os.geteuid())


def test_snapshot_refusal_keeps_symlink_and_nonregular_source_semantics(
        tmp_path: Path) -> None:
    # Symlink recipe: refused without replacing/removing link or touching target.
    recipes = tmp_path / "symlink-recipes"
    recipes.mkdir(mode=0o700)
    target = tmp_path / "target.json"
    target_bytes = _write_recipe(target, _recipe_data("sym-1", status="completed", attempts=1))
    link = recipes / "sym-1.json"
    link.symlink_to(target)
    calls: list[str] = []
    manager = _manager(tmp_path, recipes, owner_session_id="sess-A", calls=[])
    initial_state = manager.state()
    real_runner = manager._runner

    def recording_runner(*args, **kwargs):
        calls.append("called")
        return real_runner(*args, **kwargs)

    manager._runner = recording_runner  # type: ignore[method-assign]
    with pytest.raises(ToolError, match="^child_recipe_path_invalid"):
        manager.spawn("coder", "new goal", task_id="sym-1")
    assert link.is_symlink() and target.read_bytes() == target_bytes
    assert (target.stat().st_mode & 0o777) == 0o600 and calls == []
    _assert_no_spawn_allocation(manager, initial_state, calls)

    # Non-regular file at the recipe name is refused and left untouched.
    nonreg_recipes = tmp_path / "nonregular-recipes"
    nonreg_recipes.mkdir(mode=0o700)
    directory_recipe = nonreg_recipes / "dir-1.json"
    directory_recipe.mkdir()
    calls2: list[dict] = []
    manager2 = _manager(tmp_path, nonreg_recipes, owner_session_id="sess-A", calls=calls2)
    initial2 = manager2.state()
    with pytest.raises(ToolError, match="^child_recipe_path_invalid"):
        manager2.spawn("coder", "new goal", task_id="dir-1")
    assert directory_recipe.is_dir()
    _assert_no_spawn_allocation(manager2, initial2, calls2)
