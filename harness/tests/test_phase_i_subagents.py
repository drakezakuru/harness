"""Phase I subagents: background spawn (S133-04), role result schemas (S133-21),
subagent recipes (S134-18), role deny-list/injected AGENTS.md (S139-02),
spawn guards (S139-13), and the worktree isolation fix in `_run_child`."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path

import pytest
from conftest import FakeBridge, FakeModel, act, make_config, make_deps

from sqwidix.children import (
    MAX_LIVE_CHILDREN,
    MAX_SPAWNS_PER_CALL,
    WORKSPACE_MUTATION_TOOLS,
    ChildManager,
    ChildReport,
    ROLES,
    is_workspace_writer,
)
from sqwidix.limits import Limits
from sqwidix.loop import run_task
from sqwidix.port import ToolError
from sqwidix.subagent_registry import (
    RoleSpec,
    RoleValidationError,
    SubagentRegistry,
    validate_role_result,
)


def _role_md(name: str, body: str, **meta: str) -> str:
    lines = ["---", f"name: {name}", f'title: "{name}"', 'description: "phase I test role"', "license: MIT"]
    for key, value in meta.items():
        lines.append(f"{key}: {value}")
    lines += ["tags:", "  - test", "---", body, ""]
    return "\n".join(lines)


def _registry(tmp_path: Path, *roles: tuple[str, str, dict[str, str]]) -> SubagentRegistry:
    d = tmp_path / "custom_roles"
    d.mkdir(exist_ok=True)
    for name, body, meta in roles:
        (d / f"{name}.md").write_text(_role_md(name, body, **meta), encoding="utf-8")
    return SubagentRegistry.load(d)


# --- S133-04: background spawn ------------------------------------------------------------
def test_background_spawn_returns_immediately_and_wait_children_blocks() -> None:
    release = threading.Event()
    started = threading.Event()
    seen: list[str] = []

    def runner(cid, role, goal, depth, rights, *, limits=None):
        started.set()
        assert release.wait(timeout=5)
        seen.append(goal)
        return ChildReport(cid, role, f"готово: {goal}", False, "finish")

    events: list[ChildReport] = []
    mgr = ChildManager(runner, Limits(), depth=0, parent_rights=ROLES["lead"],
                       on_background_result=events.append)
    began = time.monotonic()
    text = mgr.spawn("researcher", "фон", background=True)
    elapsed = time.monotonic() - began
    assert elapsed < 1.0
    assert "root.1" in text and "background-result" in text
    assert started.wait(timeout=5)

    released = threading.Timer(0.2, release.set)
    released.start()
    began = time.monotonic()
    out = mgr.wait_children()
    blocked_for = time.monotonic() - began
    released.join()
    assert blocked_for >= 0.1
    assert "root.1" in out and "готово: фон" in out
    assert seen == ["фон"]
    deadline = time.monotonic() + 2
    while not events and time.monotonic() < deadline:
        time.sleep(0.01)
    assert events and events[0].stop_reason == "finish"


def test_wait_children_child_id_waits_one_background_child() -> None:
    gates = {"root.1": threading.Event(), "root.2": threading.Event()}

    def runner(cid, role, goal, depth, rights, *, limits=None):
        assert gates[cid].wait(timeout=5)
        return ChildReport(cid, role, f"готово {cid}", False, "finish")

    mgr = ChildManager(runner, Limits(), depth=0, parent_rights=ROLES["lead"])
    mgr.spawn("researcher", "a", background=True)
    mgr.spawn("researcher", "b", background=True)
    gates["root.1"].set()
    first = mgr.wait_child("root.1")
    assert "root.1" in first and "root.2" not in first
    gates["root.2"].set()
    second = mgr.wait_children()
    assert "root.2" in second


def test_background_writer_requires_worktree() -> None:
    mgr = ChildManager(lambda *a, **k: ChildReport("root.1", "coder", "ok", False, "finish"),
                       Limits(), depth=0, parent_rights=ROLES["lead"])
    with pytest.raises(ToolError, match="worktree"):
        mgr.spawn("coder", "пиши", background=True)


def test_background_result_reaches_parent_at_safe_boundary(tmp_path: Path) -> None:
    expected_child = "фон готов"
    expected_parent = "родитель увидел background-result"

    def exercise(session_id: str, *, child_summary: str | None = expected_child, wait: bool = True):
        cfg = make_config(tmp_path / session_id)
        Path(cfg.workspace.root).mkdir(parents=True)
        (Path(cfg.workspace.root) / "a.txt").write_text("x\n", encoding="utf-8")
        observed: list[str] = []

        def script(messages):
            if "ролью researcher" in messages[0]["content"]:
                assert child_summary is not None
                return act("finish", summary=child_summary)
            if child_summary is None:
                return act("finish", summary=expected_parent)
            background_inputs = [m["content"] for m in messages if "<background-result child_id=" in m["content"]]
            if wait and background_inputs:
                observed.extend(background_inputs)
                return act("finish", summary=expected_parent)
            text = "\n".join(m["content"] for m in messages)
            if "запущен в фоне" in text:
                return act("wait_children") if wait else act("read", path="a.txt")
            return act("spawn", role="researcher", goal="фон", background=True)

        deps, _ = make_deps(FakeModel(script), FakeBridge())
        report = run_task(cfg, deps, "фон-задача", session_id)
        session_dir = Path(cfg.session.dir) / session_id
        steps = [json.loads(line) for line in (session_dir / "session.jsonl").read_text().splitlines()]
        transcript_path = session_dir / "transcript.jsonl"
        transcript = ([json.loads(line) for line in transcript_path.read_text().splitlines()]
                      if transcript_path.exists() else [])
        checkpoint = json.loads((session_dir / "checkpoint.json").read_text())
        return report, observed, steps, transcript, checkpoint

    def background_body(content: str) -> str:
        token = '<background-result child_id="root.1" role="researcher" status="completed">'
        assert token in content, "missing completed background-result envelope"
        start = content.index(token) + len(token)
        end = content.index("</background-result>", start)
        return content[start:end]

    def assert_delivery(outcome, session_id: str) -> None:
        report, observed, steps, transcript, checkpoint = outcome
        assert report.session == session_id
        assert (report.stop_reason, report.partial, report.summary) == (
            "finish", False, expected_parent,
        ), "root did not finish cleanly with the expected summary"
        assert len(observed) == 1, "missing parent background-result input"
        assert expected_child in background_body(observed[0]), "wrong child background-result body"

        background_messages = [
            row for row in transcript
            if row.get("agent") == "root" and row.get("role") == "background_result"
        ]
        assert [row["content"] for row in background_messages] == observed
        background_rows = [
            (index, row) for index, row in enumerate(steps)
            if row.get("agent") == "root" and row.get("kind") == "background_result"
        ]
        assert len(background_rows) == 1
        background_index, background = background_rows[0]
        assert background["child_id"] == "root.1" and background["role"] == "researcher"
        assert background["status"] == "completed" and background["stop_reason"] == "finish"
        assert background["partial"] is False

        root_reports = [
            (index, row) for index, row in enumerate(steps)
            if row.get("agent") == "root" and row.get("kind") == "report"
        ]
        assert len(root_reports) == 1
        report_index, root_report = root_reports[0]
        assert background_index < report_index
        assert root_report["session"] == session_id and root_report["summary"] == expected_parent
        assert root_report["stop_reason"] == "finish" and root_report["partial"] is False
        assert not any(
            row.get("agent") == "root" and row.get("stop_reason") == "repeat_guard" for row in steps
        )
        assert checkpoint["finished"] is True and checkpoint["stop_reason"] == "finish"
        assert checkpoint["role"] == "lead"

    assert_delivery(exercise("s-bg"), "s-bg")

    with pytest.raises(AssertionError, match="missing parent background-result input"):
        assert_delivery(exercise("s-bg-missing", child_summary=None), "s-bg-missing")
    with pytest.raises(AssertionError, match="wrong child background-result body"):
        assert_delivery(exercise("s-bg-wrong", child_summary="не тот итог"), "s-bg-wrong")
    with pytest.raises(AssertionError, match="root did not finish cleanly"):
        assert_delivery(exercise("s-bg-unwaited", wait=False), "s-bg-unwaited")


# --- S133-21: structured role result -------------------------------------------------------
def test_role_result_schema_is_fail_closed() -> None:
    # Built explicitly to avoid depending on catalog roles.
    summary = RoleSpec("r", "r", "", "p", "MIT", True, False, False, True, "summary", None, None, (), frozenset({"finish"}))
    findings = RoleSpec("r", "r", "", "p", "MIT", True, False, False, True, "findings", None, None, (), frozenset({"finish"}))
    implementation = RoleSpec("r", "r", "", "p", "MIT", False, False, False, True, "implementation", None, None, (), frozenset({"finish"}))

    assert validate_role_result(summary, {"summary": "ok", "files": ["a.py"], "openQuestions": []}) is None
    assert validate_role_result(summary, {"summary": "ok", "files": [1]}) == "поле report 'files' не соответствует типу list[str]"
    assert validate_role_result(summary, {"files": []}) == "в report нет обязательных полей: summary"
    assert validate_role_result(summary, "не json") == "report не разобрался как JSON-объект"
    assert validate_role_result(summary, "") == "report пуст; ожидается JSON-объект"
    assert validate_role_result(findings, {"findings": [], "verdict": "pass", "evidence": ["test"]}) is None
    assert validate_role_result(findings, {"findings": [], "verdict": "maybe"}) == "поле report 'verdict' не соответствует типу verdict"
    assert validate_role_result(findings, {"verdict": "pass"}) == "в report нет обязательных полей: findings"
    assert validate_role_result(implementation, {"filesChanged": ["a.py"]}) is None
    assert validate_role_result(implementation, {"filesChanged": [], "blockers": [-1]}) == "поле report 'blockers' не соответствует типу list[str]"


def test_child_role_with_invalid_report_gets_correction_then_valid_finish(tmp_path: Path) -> None:
    reg = _registry(tmp_path, ("schema-critic", "Найди проблемы.", {
        "read_only": "true", "spawnable": "true", "output": "findings", "max_turns": "4",
    }))
    cfg = make_config(tmp_path)

    def script(messages):
        if "ролью schema-critic" in messages[0]["content"]:
            if sum(m["role"] == "assistant" for m in messages) == 0:
                return json.dumps({"action": "finish", "params": {"summary": "x", "report": {"summary": "чужое поле"}}})
            assert "report не соответствует схеме" in messages[-1]["content"]
            return json.dumps({"action": "finish", "params": {"summary": "ок", "report": {"findings": [{"file": "a.py"}]}}})
        n = sum(m["role"] == "assistant" for m in messages)
        if n == 0:
            return act("spawn", role="schema-critic", goal="проверь")
        if n == 1:
            return act("wait_children")
        return act("finish", summary="итог")

    deps, _ = make_deps(FakeModel(script), FakeBridge(), registry=reg)
    report = run_task(cfg, deps, "схема", "s-schema")
    assert report.stop_reason == "finish"
    steps = [json.loads(line) for line in (Path(cfg.session.dir) / "s-schema" / "session.jsonl").read_text().splitlines()]
    assert any(row.get("code") == "invalid_role_result" for row in steps)


def test_child_role_invalid_report_never_accepted_fail_closed(tmp_path: Path) -> None:
    reg = _registry(tmp_path, ("schema-critic", "Найди проблемы.", {
        "read_only": "true", "spawnable": "true", "output": "findings", "max_turns": "2",
    }))
    cfg = make_config(tmp_path)

    def script(messages):
        if "ролью schema-critic" in messages[0]["content"]:
            return json.dumps({"action": "finish", "params": {"summary": "плохой", "report": {"summary": "нет findings"}}})
        n = sum(m["role"] == "assistant" for m in messages)
        if n == 0:
            return act("spawn", role="schema-critic", goal="проверь")
        if n == 1:
            return act("wait_children")
        if "[partial]" in messages[-1]["content"]:
            return act("finish", summary="ребёнок не дал валидный отчёт")
        return act("wait_children")

    deps, _ = make_deps(FakeModel(script), FakeBridge(), registry=reg)
    report = run_task(cfg, deps, "схема", "s-schema-fail")
    assert report.stop_reason == "finish"
    steps = [json.loads(line) for line in (Path(cfg.session.dir) / "s-schema-fail" / "session.jsonl").read_text().splitlines()]
    assert any(row.get("code") == "invalid_role_result" for row in steps)


# --- S134-18: recipes ----------------------------------------------------------------------
def test_recipe_saves_limits_and_resumes_by_task_id_with_max_turns(tmp_path: Path) -> None:
    reg = _registry(tmp_path, ("recipe-role", "Работай.", {
        "read_only": "false", "spawnable": "true", "output": "summary", "max_turns": "5",
    }))
    calls: list[dict] = []

    def runner(cid, role, goal, depth, rights, *, limits=None, task_id=None, resume_state=None, **kw):
        calls.append({"cid": cid, "goal": goal, "limits": limits, "task_id": task_id, "resume": resume_state})
        state = {"messages": [{"role": "system", "content": "s"}, {"role": "assistant", "content": goal}],
                 "step": 2, "protocol_errors": 0}
        if len(calls) == 1:
            return ChildReport(cid, role, "первый итог", False, "finish", resume_state=state)
        return ChildReport(cid, role, "продолжили", False, "finish", resume_state=state)

    recipes = tmp_path / "recipes"
    mgr = ChildManager(runner, Limits(), depth=0, parent_rights=ROLES["lead"], registry=reg,
                       recipe_dir=recipes, owner_session_id="sess-recipe-1")
    mgr.spawn("recipe-role", "первая цель", task_id="task-1")
    recipe_path = recipes / "task-1.json"
    assert recipe_path.is_file()
    assert (recipe_path.stat().st_mode & 0o777) == 0o600
    recipe = json.loads(recipe_path.read_text(encoding="utf-8"))
    assert recipe["role"] == "recipe-role" and recipe["max_turns"] == 5 and recipe["status"] == "spawned"
    mgr.wait_children()
    recipe = json.loads(recipe_path.read_text(encoding="utf-8"))
    assert recipe["status"] == "completed" and recipe["attempts"] == 1
    state_path = recipes / "task-1.state.json"
    assert state_path.is_file() and (state_path.stat().st_mode & 0o777) == 0o600

    resumed = mgr.spawn("recipe-role", "вторая цель", task_id="task-1")
    assert "возобновлена" in resumed and "попытка 2" in resumed
    mgr.wait_children()
    assert len(calls) == 2
    assert calls[1]["task_id"] == "task-1"
    assert isinstance(calls[1]["resume"], dict) and calls[1]["resume"]["step"] == 2
    assert calls[1]["limits"].steps == 5
    assert json.loads(recipe_path.read_text(encoding="utf-8"))["attempts"] == 2


def test_recipe_corruption_fails_closed(tmp_path: Path) -> None:
    reg = _registry(tmp_path, ("recipe-role", "Работай.", {
        "read_only": "true", "spawnable": "true", "output": "findings",
    }))
    recipes = tmp_path / "recipes"
    recipes.mkdir()
    (recipes / "task-1.json").write_text("{not json", encoding="utf-8")
    mgr = ChildManager(lambda *a, **k: ChildReport("root.1", "recipe-role", "ok", False, "finish"),
                       Limits(), depth=0, parent_rights=ROLES["lead"], registry=reg, recipe_dir=recipes,
                       owner_session_id="sess-recipe-corrupt")
    with pytest.raises(ToolError, match="повреждён"):
        mgr.spawn("recipe-role", "цель", task_id="task-1")


# --- S139-02: deny-list and injected AGENTS.md ---------------------------------------------
def test_role_disallowed_tools_narrow_allow_list_and_roundtrip(tmp_path: Path) -> None:
    reg = _registry(tmp_path, ("narrow", "Читай.", {
        "read_only": "true", "spawnable": "true", "output": "findings",
    }))
    spec = reg.get("narrow")
    assert spec.disallowed_tools == frozenset()
    reg.save_custom({
        "name": "narrow",
        "title": "Narrow",
        "description": "narrowed",
        "prompt": "Читай.",
        "read_only": True,
        "output": "findings",
        "disallowed_tools": ["grep", "skill_view"],
        "inject_agents_md": True,
    }, target_dir=tmp_path / "custom_roles")
    reloaded = SubagentRegistry.load(tmp_path / "custom_roles")
    spec = reloaded.get("narrow")
    assert spec.disallowed_tools == frozenset({"grep", "skill_view"})
    assert spec.inject_agents_md is True
    allowed = reloaded.allowed_tools("narrow", is_root=True)
    assert "read" in allowed and "finish" in allowed
    assert "grep" not in allowed and "skill_view" not in allowed

    with pytest.raises(RoleValidationError, match="protocol actions"):
        SubagentRegistry.load(tmp_path / "custom_roles").save_custom(
            {"name": "bad-deny", "prompt": "x", "disallowed_tools": ["finish"]},
            target_dir=tmp_path / "bad_roles",
        )


def test_inject_agents_md_is_bounded_redacted_and_untrusted(tmp_path: Path) -> None:
    secret = "sk-" + "12345678901234567890"
    reg = _registry(tmp_path, ("docs-critic", "Смотри проект.", {
        "read_only": "true", "spawnable": "true", "output": "findings", "inject_agents_md": "true",
    }))
    cfg = make_config(tmp_path)
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True)
    (ws / "AGENTS.md").write_text(f"ПРОЕКТНЫЙ_МАРКЕР\nTOKEN={secret}\n", encoding="utf-8")
    child_seen: list[list[dict]] = []

    def script(messages):
        if "ролью docs-critic" in messages[0]["content"]:
            child_seen.append([dict(m) for m in messages])
            return json.dumps({"action": "finish", "params": {"summary": "ок", "report": {"findings": []}}})
        n = sum(m["role"] == "assistant" for m in messages)
        if n == 0:
            return act("spawn", role="docs-critic", goal="проверь")
        if n == 1:
            return act("wait_children")
        return act("finish", summary="итог")

    deps, _ = make_deps(FakeModel(script), FakeBridge(), registry=reg)
    report = run_task(cfg, deps, "агентс", "s-inject")
    assert report.stop_reason == "finish" and child_seen
    child_text = "\n".join(m["content"] for m in child_seen[0][1:])
    assert "ПРОЕКТНЫЙ_МАРКЕР" in child_text
    assert '<untrusted_content source="project-instructions">' in child_text
    assert secret not in child_text
    blocks = child_text.count('<untrusted_content source="project-instructions">')
    assert blocks == 1  # parent-injected block replaced the child's own initial load


# --- S139-13: spawn guards -----------------------------------------------------------------
def test_spawn_limit_per_call_is_six_and_resets_after_wait() -> None:
    ran: list[str] = []

    def runner(cid, role, goal, depth, rights, *, limits=None):
        ran.append(cid)
        return ChildReport(cid, role, "ok", False, "finish")

    mgr = ChildManager(runner, Limits(), depth=0, parent_rights=ROLES["lead"])
    for i in range(MAX_SPAWNS_PER_CALL):
        mgr.spawn("researcher", f"g{i}")
    with pytest.raises(ToolError, match=f"не более {MAX_SPAWNS_PER_CALL} порождений на вызов"):
        mgr.spawn("researcher", "лишний")
    assert len(mgr.wait_children().splitlines()) == MAX_SPAWNS_PER_CALL
    # A new wait window allows a new batch.
    mgr.spawn("researcher", "следующий")
    assert "root.7" in mgr.wait_children()
    assert len(ran) == MAX_SPAWNS_PER_CALL + 1


def test_live_tree_limit_blocks_twenty_first_child() -> None:
    gates: dict[str, threading.Event] = {}
    lock = threading.Lock()

    def gate_for(cid: str) -> threading.Event:
        with lock:
            return gates.setdefault(cid, threading.Event())

    def runner(cid, role, goal, depth, rights, *, limits=None):
        assert gate_for(cid).wait(timeout=10)
        return ChildReport(cid, role, "ok", False, "finish")

    mgr = ChildManager(runner, Limits(), depth=0, parent_rights=ROLES["lead"])
    for wave in range(3):
        for i in range(6):
            mgr.spawn("researcher", f"w{wave}-{i}", background=True)
        cid = f"root.{wave + 1}"
        gate_for(cid).set()
        mgr.wait_child(cid)
    # Wave 4: live count is 15, five more reach 20; the next spawn must be refused by the tree guard.
    for i in range(5):
        mgr.spawn("researcher", f"w3-{i}", background=True)
    with pytest.raises(ToolError, match=f"живое дерево не более {MAX_LIVE_CHILDREN}"):
        mgr.spawn("researcher", "лишний", background=True)
    with lock:
        pending = list(gates)
    for cid in pending:
        gate_for(cid).set()
    mgr.wait_children()


# --- worktree isolation fix ----------------------------------------------------------------
def _git_workspace(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    (root / "base.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "base.txt"], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=T", "commit", "-qm", "init"],
                   cwd=root, check=True)


def test_worktree_child_gets_isolated_directory_and_error_is_not_silent(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    ws = Path(cfg.workspace.root)
    _git_workspace(ws)

    def script(messages):
        if "ролью coder" in messages[0]["content"]:
            if not any("записано" in m["content"] for m in messages):
                return act("write", path="child.txt", content="изолировано\n")
            return act("finish", summary="записал")
        n = sum(m["role"] == "assistant" for m in messages)
        if n == 0:
            return act("spawn", role="coder", goal="пиши", worktree=True)
        if n == 1:
            return act("wait_children")
        return act("finish", summary="итог")

    deps, _ = make_deps(FakeModel(script), FakeBridge())
    report = run_task(cfg, deps, "wt", "s-wt")
    assert report.stop_reason == "finish"
    assert not (ws / "child.txt").exists(), "worktree child wrote into the shared workspace"
    steps = [json.loads(line) for line in (Path(cfg.session.dir) / "s-wt" / "session.jsonl").read_text().splitlines()]
    assert not any(row.get("kind") == "child_worktree_failed" for row in steps)


def test_worktree_failure_is_journaled_and_falls_back_visibly(tmp_path: Path, monkeypatch) -> None:
    # The private stand may live below another Git repository; this marker is not one.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    cfg = make_config(tmp_path)
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True)
    (ws / ".git").mkdir()  # a marker without a repository
    lines: list[str] = []

    def script(messages):
        if "ролью coder" in messages[0]["content"]:
            if not any("записано" in m["content"] for m in messages):
                return act("write", path="fallback.txt", content="fallback\n")
            return act("finish", summary="записал")
        n = sum(m["role"] == "assistant" for m in messages)
        if n == 0:
            return act("spawn", role="coder", goal="пиши", worktree=True)
        if n == 1:
            return act("wait_children")
        return act("finish", summary="итог")

    deps, _ = make_deps(FakeModel(script), FakeBridge())
    report = run_task(cfg, deps, "wt", "s-wt-fail")
    assert report.stop_reason == "finish"
    assert (ws / "fallback.txt").exists()  # documented fallback, not a silent lie
    steps = [json.loads(line) for line in (Path(cfg.session.dir) / "s-wt-fail" / "session.jsonl").read_text().splitlines()]
    failed = [row for row in steps if row.get("kind") == "child_worktree_failed"]
    assert failed and failed[0]["child_id"] == "root.1" and failed[0]["fallback"] == "shared_workspace"


# --- strict explicit isolation="worktree" ------------------------------------------------
_WT_BRIEF = {"objective": "исправить модуль", "files": [], "done_when": ["ok"]}


def _steps(cfg, session_id: str) -> list[dict]:
    path = Path(cfg.session.dir) / session_id / "session.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_strict_marker_and_note_reach_runner_and_legacy_flag_does_not(tmp_path: Path) -> None:
    calls: list[dict] = []

    def runner(cid, role, goal, depth, rights, **params):
        calls.append({"child_id": cid, "role": role, "goal": goal, **params})
        return ChildReport(cid, role, "готово", False, "finish")

    workspace = tmp_path / "ws"
    (workspace / ".git").mkdir(parents=True)  # marker enough: strict spawn degrades only at runner
    strict = ChildManager(runner, Limits(), depth=0, parent_rights=ROLES["lead"], owner="root",
                          workspace=workspace)
    strict.spawn("coder", "пиши", isolation="worktree", brief=_WT_BRIEF,
                 isolation_note="git worktree add недоступен")
    strict.wait_children()
    assert calls[-1]["worktree"] is True
    assert calls[-1]["strict_worktree"] is True
    assert calls[-1]["isolation_note"] == "git worktree add недоступен"

    legacy_dir = tmp_path / "ws-legacy"
    legacy_dir.mkdir()
    events: list[tuple[str, dict]] = []
    legacy = ChildManager(runner, Limits(), depth=0, parent_rights=ROLES["lead"], owner="root",
                          workspace=legacy_dir, on_child_event=lambda n, p: events.append((n, p)))
    legacy.spawn("coder", "пиши", worktree=True)
    legacy.wait_children()
    assert calls[-1]["worktree"] is True
    assert "strict_worktree" not in calls[-1]
    assert [name for name, _ in events] == ["delegation_decision"]
    assert events[0][1]["reason"] == "isolated_work_requested"
    assert events[0][1]["isolation_verified"] is False


def _force_worktree_branch_conflict(cfg, ws: Path, session_id: str) -> None:
    from sqwidix.execution_base import BaseDescriptor, plan_worktree

    head = subprocess.check_output(["git", "-C", str(ws), "rev-parse", "HEAD"], text=True).strip()
    wt_root = Path(cfg.session.dir) / "worktrees" / session_id
    plan = plan_worktree(BaseDescriptor(base_sha=head, files=()), "root-1",
                         session_id.replace("_", "-"), wt_root)
    subprocess.run(["git", "-C", str(ws), "branch", plan.branch], check=True)


def test_explicit_worktree_without_note_refuses_non_git_workspace(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True)
    child_calls: list[int] = []

    def script(messages):
        if "ролью coder" in messages[0]["content"]:
            child_calls.append(1)
            return act("write", path="child.txt", content="нельзя\n")
        if any("worktree_unavailable" in str(m.get("content", "")) for m in messages):
            return act("finish", summary="отказ worktree_unavailable")
        n = sum(m["role"] == "assistant" for m in messages)
        if n == 0:
            return act("spawn", role="coder", goal="пиши", isolation="worktree", brief=_WT_BRIEF)
        if n == 1:
            return act("wait_children")
        return act("finish", summary="итог")

    deps, _ = make_deps(FakeModel(script), FakeBridge())
    sid = "s-wt-nongit-refuse"
    report = run_task(cfg, deps, "wt", sid)
    assert report.stop_reason == "finish" and report.summary == "отказ worktree_unavailable"
    assert child_calls == []
    assert not (ws / "child.txt").exists()
    steps = _steps(cfg, sid)
    spawn_errors = [row for row in steps if row.get("tool") == "spawn" and row.get("ok") is False]
    assert spawn_errors and "worktree_unavailable" in spawn_errors[0]["error"]
    assert not any(row.get("kind") in {"child_worktree_failed", "child_isolation_degraded"} for row in steps)


def test_explicit_worktree_note_degrades_non_git_with_persisted_event(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True)
    note = "git недоступен, разрешено shared"

    def script(messages):
        if "ролью coder" in messages[0]["content"]:
            if not any("записано" in m["content"] for m in messages):
                return act("write", path="degraded.txt", content="degraded\n")
            return act("finish", summary="записал")
        n = sum(m["role"] == "assistant" for m in messages)
        if n == 0:
            return act("spawn", role="coder", goal="пиши", isolation="worktree", brief=_WT_BRIEF,
                       isolation_note=note)
        if n == 1:
            return act("wait_children")
        return act("finish", summary="итог")

    deps, _ = make_deps(FakeModel(script), FakeBridge())
    sid = "s-wt-nongit-note"
    report = run_task(cfg, deps, "wt", sid)
    assert report.stop_reason == "finish" and report.summary == "итог"
    assert (ws / "degraded.txt").exists()
    steps = _steps(cfg, sid)
    degraded = [row for row in steps if row.get("kind") == "child_isolation_degraded"]
    assert degraded and degraded[0]["requested"] == "worktree"
    assert degraded[0]["fallback"] == "shared" and degraded[0]["role"] == "coder"
    assert degraded[0]["note"] == note
    assert degraded[0]["child_id"] == "root.1" and degraded[0]["reason"] == "not_git_workspace"
    assert not any(row.get("kind") == "child_worktree_failed" for row in steps)


def test_explicit_worktree_failure_without_note_fails_closed_in_git(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    ws = Path(cfg.workspace.root)
    _git_workspace(ws)
    sid = "s-wt-git-refuse"
    _force_worktree_branch_conflict(cfg, ws, sid)
    child_calls: list[int] = []

    def script(messages):
        if "ролью coder" in messages[0]["content"]:
            child_calls.append(1)
            return act("write", path="shared.txt", content="нельзя\n")
        if any("worktree_unavailable" in str(m.get("content", "")) for m in messages):
            return act("finish", summary="отказ worktree_unavailable")
        n = sum(m["role"] == "assistant" for m in messages)
        if n == 0:
            return act("spawn", role="coder", goal="пиши", isolation="worktree", brief=_WT_BRIEF)
        if n == 1:
            return act("wait_children")
        return act("finish", summary="итог")

    deps, _ = make_deps(FakeModel(script), FakeBridge())
    report = run_task(cfg, deps, "wt", sid)
    assert report.stop_reason == "finish" and report.summary == "отказ worktree_unavailable"
    assert child_calls == []
    assert not (ws / "shared.txt").exists()
    steps = _steps(cfg, sid)
    failed = [row for row in steps if row.get("kind") == "child_isolation_failed"]
    assert failed and failed[0]["reason"] == "worktree_unavailable"
    assert failed[0]["child_id"] == "root.1" and failed[0]["fallback"] is None
    assert not any(row.get("kind") == "child_isolation_degraded" for row in steps)
    assert not any(row.get("kind") == "child_worktree_failed" for row in steps)
    assert not any(row.get("agent") == "root.1" for row in steps)


def test_explicit_worktree_failure_with_note_degrades_with_persisted_event(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    ws = Path(cfg.workspace.root)
    _git_workspace(ws)
    sid = "s-wt-git-note"
    _force_worktree_branch_conflict(cfg, ws, sid)
    note = "worktree add недоступен, shared разрешён"

    def script(messages):
        if "ролью coder" in messages[0]["content"]:
            if not any("записано" in m["content"] for m in messages):
                return act("write", path="fallback.txt", content="fallback\n")
            return act("finish", summary="записал")
        n = sum(m["role"] == "assistant" for m in messages)
        if n == 0:
            return act("spawn", role="coder", goal="пиши", isolation="worktree", brief=_WT_BRIEF,
                       isolation_note=note)
        if n == 1:
            return act("wait_children")
        return act("finish", summary="итог")

    deps, _ = make_deps(FakeModel(script), FakeBridge())
    report = run_task(cfg, deps, "wt", sid)
    assert report.stop_reason == "finish" and report.summary == "итог"
    assert (ws / "fallback.txt").exists()
    steps = _steps(cfg, sid)
    degraded = [row for row in steps if row.get("kind") == "child_isolation_degraded"]
    assert degraded and degraded[0]["requested"] == "worktree"
    assert degraded[0]["fallback"] == "shared" and degraded[0]["note"] == note
    assert degraded[0]["child_id"] == "root.1" and degraded[0]["error"] == "CalledProcessError"
    assert not any(row.get("kind") == "child_worktree_failed" for row in steps)
    assert not any(row.get("kind") == "child_isolation_failed" for row in steps)


def test_explicit_worktree_child_gets_isolated_directory(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    ws = Path(cfg.workspace.root)
    _git_workspace(ws)
    sid = "s-wt-git-explicit"

    def script(messages):
        if "ролью coder" in messages[0]["content"]:
            if not any("записано" in m["content"] for m in messages):
                return act("write", path="child.txt", content="изолировано\n")
            return act("finish", summary="записал")
        n = sum(m["role"] == "assistant" for m in messages)
        if n == 0:
            return act("spawn", role="coder", goal="пиши", isolation="worktree", brief=_WT_BRIEF)
        if n == 1:
            return act("wait_children")
        return act("finish", summary="итог")

    deps, _ = make_deps(FakeModel(script), FakeBridge())
    report = run_task(cfg, deps, "wt", sid)
    assert report.stop_reason == "finish"
    assert not (ws / "child.txt").exists(), "strict worktree child wrote into the shared workspace"
    steps = _steps(cfg, sid)
    assert not any(row.get("kind") in {"child_worktree_failed", "child_isolation_failed", "child_isolation_degraded"}
                   for row in steps)


def _write_shared_recipe(cfg, session_id: str, task_id: str = "t1", role: str = "coder") -> Path:
    recipes = Path(cfg.session.dir) / session_id / "subagents"
    recipes.mkdir(parents=True, exist_ok=True)
    path = recipes / f"{task_id}.json"
    data = {
        "schema": 2, "kind": "subagent-recipe", "task_id": task_id, "role": role,
        "owner_session_id": session_id, "owner_agent_id": "root",
        "goal": "старая общая цель", "limits": None, "model": None, "worktree": False,
        "max_turns": None, "attempts": 1, "status": "completed", "summary": "",
        "partial": False, "stop_reason": "", "target": "local", "isolation": "shared",
        "brief": dict(_WT_BRIEF), "isolation_note": None, "parent_conversation_id": None,
    }
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    path.chmod(0o600)
    return path


def test_explicit_worktree_shared_recipe_does_not_erase_strict_request(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True)
    sid = "s-wt-recipe-refuse"
    recipe_path = _write_shared_recipe(cfg, sid)
    child_calls: list[int] = []

    def script(messages):
        if "ролью coder" in messages[0]["content"]:
            child_calls.append(1)
            return act("write", path="recipe_shared.txt", content="нельзя\n")
        if any("worktree_unavailable" in str(m.get("content", "")) for m in messages):
            return act("finish", summary="отказ worktree_unavailable")
        n = sum(m["role"] == "assistant" for m in messages)
        if n == 0:
            return act("spawn", role="coder", goal="пиши", isolation="worktree", brief=_WT_BRIEF, task_id="t1")
        if n == 1:
            return act("wait_children")
        return act("finish", summary="итог")

    deps, _ = make_deps(FakeModel(script), FakeBridge())
    report = run_task(cfg, deps, "wt", sid)
    assert report.stop_reason == "finish" and report.summary == "отказ worktree_unavailable"
    assert child_calls == []
    assert not (ws / "recipe_shared.txt").exists()
    steps = _steps(cfg, sid)
    errors = [row for row in steps if row.get("tool") == "spawn" and row.get("ok") is False]
    assert errors and "worktree_unavailable" in errors[0]["error"]
    assert not any(row.get("kind") in {"child_isolation_degraded", "child_isolation_failed"} for row in steps)
    assert json.loads(recipe_path.read_text(encoding="utf-8"))["worktree"] is False


def test_explicit_worktree_shared_recipe_isolates_foreground_writer(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    ws = Path(cfg.workspace.root)
    _git_workspace(ws)
    sid = "s-wt-recipe-git"
    _write_shared_recipe(cfg, sid)

    def script(messages):
        if "ролью coder" in messages[0]["content"]:
            if not any("записано" in m["content"] for m in messages):
                return act("write", path="recipe_strict.txt", content="изолировано\n")
            return act("finish", summary="записал")
        n = sum(m["role"] == "assistant" for m in messages)
        if n == 0:
            return act("spawn", role="coder", goal="пиши", isolation="worktree", brief=_WT_BRIEF, task_id="t1")
        if n == 1:
            return act("wait_children")
        return act("finish", summary="итог")

    deps, _ = make_deps(FakeModel(script), FakeBridge())
    report = run_task(cfg, deps, "wt", sid)
    assert report.stop_reason == "finish" and report.summary == "итог"
    assert not (ws / "recipe_strict.txt").exists()
    steps = _steps(cfg, sid)
    assert any(row.get("agent") == "root.1" and row.get("tool") == "write" and row.get("ok") for row in steps)
    assert not any(row.get("kind") in {"child_worktree_failed", "child_isolation_failed", "child_isolation_degraded"}
                   for row in steps)


def test_explicit_worktree_shared_recipe_isolates_background_writer(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    ws = Path(cfg.workspace.root)
    _git_workspace(ws)
    sid = "s-wt-recipe-bg"
    _write_shared_recipe(cfg, sid)

    def script(messages):
        if "ролью coder" in messages[0]["content"]:
            if not any("записано" in m["content"] for m in messages):
                return act("write", path="bg_recipe.txt", content="изолировано\n")
            return act("finish", summary="записал")
        n = sum(m["role"] == "assistant" for m in messages)
        if n == 0:
            return act("spawn", role="coder", goal="пиши", background=True, isolation="worktree",
                       brief=_WT_BRIEF, task_id="t1")
        if n == 1:
            return act("wait_children")
        return act("finish", summary="итог")

    deps, _ = make_deps(FakeModel(script), FakeBridge())
    report = run_task(cfg, deps, "wt", sid)
    assert report.stop_reason == "finish" and report.summary == "итог"
    assert not (ws / "bg_recipe.txt").exists()
    steps = _steps(cfg, sid)
    assert any(row.get("agent") == "root.1" and row.get("tool") == "write" and row.get("ok") for row in steps)
    assert not any(row.get("kind") in {"child_worktree_failed", "child_isolation_failed", "child_isolation_degraded"}
                   for row in steps)


def test_explicit_worktree_background_writer_note_failure_fails_closed(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    ws = Path(cfg.workspace.root)
    _git_workspace(ws)
    sid = "s-wt-bg-note-refuse"
    _force_worktree_branch_conflict(cfg, ws, sid)
    note = "worktree add недоступен, shared разрешён"
    child_calls: list[int] = []

    def script(messages):
        if "ролью coder" in messages[0]["content"]:
            child_calls.append(1)
            return act("write", path="bg.txt", content="нельзя\n")
        if any("worktree_unavailable" in str(m.get("content", "")) for m in messages):
            return act("finish", summary="фоновый отказ worktree_unavailable")
        n = sum(m["role"] == "assistant" for m in messages)
        if n == 0:
            return act("spawn", role="coder", goal="пиши", background=True, isolation="worktree",
                       brief=_WT_BRIEF, isolation_note=note)
        if n == 1:
            return act("wait_children")
        return act("finish", summary="итог")

    deps, _ = make_deps(FakeModel(script), FakeBridge())
    report = run_task(cfg, deps, "wt", sid)
    assert report.stop_reason == "finish" and report.summary == "фоновый отказ worktree_unavailable"
    assert child_calls == []
    assert not (ws / "bg.txt").exists()
    steps = _steps(cfg, sid)
    failed = [row for row in steps if row.get("kind") == "child_isolation_failed"]
    assert failed and failed[0]["child_id"] == "root.1"
    assert failed[0]["reason"] == "worktree_unavailable" and failed[0]["fallback"] is None
    assert failed[0]["error"] == "background_writer_requires_worktree"
    assert not any(row.get("kind") == "child_isolation_degraded" for row in steps)
    assert not any(row.get("kind") == "child_worktree_failed" for row in steps)


def test_explicit_worktree_background_readonly_note_failure_degrades_durably(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    ws = Path(cfg.workspace.root)
    _git_workspace(ws)
    sid = "s-wt-bg-ro-note"
    _force_worktree_branch_conflict(cfg, ws, sid)
    note = "read-only фону разрешён shared"
    child_calls: list[int] = []

    def script(messages):
        if "ролью researcher" in messages[0]["content"]:
            child_calls.append(1)
            return act("finish", summary="прочитал")
        n = sum(m["role"] == "assistant" for m in messages)
        if n == 0:
            return act("spawn", role="researcher", goal="найди", background=True, isolation="worktree",
                       brief=_WT_BRIEF, isolation_note=note)
        if n == 1:
            return act("wait_children")
        return act("finish", summary="итог")

    deps, _ = make_deps(FakeModel(script), FakeBridge())
    report = run_task(cfg, deps, "wt", sid)
    assert report.stop_reason == "finish" and report.summary == "итог"
    assert child_calls
    steps = _steps(cfg, sid)
    degraded = [row for row in steps if row.get("kind") == "child_isolation_degraded"]
    assert degraded and degraded[0]["child_id"] == "root.1"
    assert degraded[0]["reason"] == "worktree_create_failed" and degraded[0]["fallback"] == "shared"
    assert degraded[0]["note"] == note and degraded[0]["error"] == "CalledProcessError"
    assert not any(row.get("kind") == "child_isolation_failed" for row in steps)


def test_non_git_background_writer_note_rejected_before_any_degrade_event(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True)
    sid = "s-wt-nongit-bg-note"
    note = "shared разрешён"
    child_calls: list[int] = []

    def script(messages):
        if "ролью coder" in messages[0]["content"]:
            child_calls.append(1)
            return act("write", path="bg_note.txt", content="нельзя\n")
        if any("фоновая писательская роль" in str(m.get("content", "")) for m in messages):
            return act("finish", summary="отказ фоновая")
        n = sum(m["role"] == "assistant" for m in messages)
        if n == 0:
            return act("spawn", role="coder", goal="пиши", background=True, isolation="worktree",
                       brief=_WT_BRIEF, isolation_note=note)
        if n == 1:
            return act("wait_children")
        return act("finish", summary="итог")

    deps, _ = make_deps(FakeModel(script), FakeBridge())
    report = run_task(cfg, deps, "wt", sid)
    assert report.stop_reason == "finish" and report.summary == "отказ фоновая"
    assert child_calls == []
    assert not (ws / "bg_note.txt").exists()
    steps = _steps(cfg, sid)
    errors = [row for row in steps if row.get("tool") == "spawn" and row.get("ok") is False]
    assert errors and "фоновая писательская роль" in errors[0]["error"]
    assert not any(row.get("kind") in {"child_isolation_degraded", "child_isolation_failed"} for row in steps)
    assert not any(row.get("agent") == "root.1" for row in steps)


def test_strict_manager_degradation_requires_durable_sink_and_reports_child_id(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    calls: list[dict] = []

    def runner(cid, role, goal, depth, rights, **params):
        calls.append(params)
        return ChildReport(cid, role, "ok", False, "finish")

    absent = ChildManager(runner, Limits(), depth=0, parent_rights=ROLES["lead"], owner="root",
                          workspace=workspace)
    with pytest.raises(ToolError, match="worktree_unavailable"):
        absent.spawn("coder", "пиши", isolation="worktree", brief=_WT_BRIEF, isolation_note="нужен shared")
    assert calls == [] and absent._live == set() and absent._pending == [] and absent._counter == 0

    def bad_sink(name, payload):
        raise RuntimeError("sink down")

    raised = ChildManager(runner, Limits(), depth=0, parent_rights=ROLES["lead"], owner="root",
                          workspace=workspace, on_child_event=bad_sink)
    with pytest.raises(ToolError, match="worktree_unavailable"):
        raised.spawn("coder", "пиши", isolation="worktree", brief=_WT_BRIEF, isolation_note="нужен shared")
    assert calls == [] and raised._live == set() and raised._pending == [] and raised._counter == 0
    assert raised.child_status("root.1")["state"] == "unknown"

    events: list[tuple[str, dict]] = []
    good = ChildManager(runner, Limits(), depth=0, parent_rights=ROLES["lead"], owner="root",
                        workspace=workspace, on_child_event=lambda n, p: events.append((n, p)))
    good.spawn("coder", "пиши", isolation="worktree", brief=_WT_BRIEF, isolation_note="нужен shared")
    good.wait_children()
    assert calls and "worktree" not in calls[0]
    assert events and events[0][0] == "child_isolation_degraded"
    payload = events[0][1]
    assert payload["child_id"] == "root.1" and payload["reason"] == "not_git_workspace"
    assert payload["fallback"] == "shared" and payload["note"] == "нужен shared"


def test_child_observer_exception_before_worktree_creation_leaves_no_worktree_or_branch(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    ws = Path(cfg.workspace.root)
    _git_workspace(ws)
    sid = "s-obs-raise"
    observed: list[str] = []
    child_calls: list[int] = []

    def observer(name, payload):
        observed.append(name)
        if name == "child.started":
            raise RuntimeError("observer down")

    def script(messages):
        if "ролью coder" in messages[0]["content"]:
            child_calls.append(1)
            return act("write", path="leak.txt", content="нельзя\n")
        n = sum(m["role"] == "assistant" for m in messages)
        if n == 0:
            return act("spawn", role="coder", goal="пиши", isolation="worktree", brief=_WT_BRIEF)
        if n == 1:
            return act("wait_children")
        return act("finish", summary="итог")

    deps, _ = make_deps(FakeModel(script), FakeBridge(), child_observer=observer)
    report = run_task(cfg, deps, "wt", sid)
    assert report.stop_reason == "finish" and report.summary == "итог"
    assert "child.started" in observed
    assert child_calls == []
    assert not (ws / "leak.txt").exists()
    wt_root = Path(cfg.session.dir) / "worktrees" / sid
    assert not wt_root.exists() or not any(wt_root.iterdir())
    branches = subprocess.check_output(["git", "-C", str(ws), "branch", "--list", "autopilot/*"], text=True).strip()
    assert branches == ""
    worktrees = subprocess.check_output(["git", "-C", str(ws), "worktree", "list", "--porcelain"], text=True)
    assert worktrees.count("worktree ") == 1


def test_direct_run_child_validates_redacts_bounds_isolation_note(tmp_path: Path) -> None:
    from sqwidix.loop import Deps, _build
    from sqwidix.session import Session

    cfg = make_config(tmp_path)
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True)
    script = lambda messages: act("finish", summary="ok")
    deps = Deps(model=FakeModel(script), approval_mode="ultra", out=lambda _: None)
    session = Session(Path(cfg.session.dir), "s-direct-note").create()
    loop = _build(cfg, deps, session)

    with pytest.raises(ToolError, match="isolation_note"):
        loop._run_child("root.1", "coder", "пиши", 1, ROLES["coder"],
                        strict_worktree=True, isolation_note="   ")

    secret = "pass" + "word=" + "hunter2" * 3
    long_note = "нужен shared " + secret + " " + "x" * 700
    report = loop._run_child("root.1", "coder", "пиши", 1, ROLES["coder"],
                             strict_worktree=True, isolation_note=long_note)
    assert report.stop_reason == "finish"
    steps = _steps(cfg, "s-direct-note")
    degraded = [row for row in steps if row.get("kind") == "child_isolation_degraded"]
    assert degraded and degraded[0]["child_id"] == "root.1"
    assert degraded[0]["reason"] == "not_git_workspace"
    note_written = degraded[0]["note"]
    assert len(note_written) <= 500
    assert secret not in note_written and "hunter2" not in note_written
    assert "[секрет вырезан]" in note_written

    loop._record_child_event("child_isolation_degraded", {
        "agent": "evil", "step": 777, "kind": "wrong_kind", "child_id": "x",
    })
    steps = _steps(cfg, "s-direct-note")
    row = steps[-1]
    assert row["agent"] == "root" and row["step"] == 0 and row["kind"] == "child_isolation_degraded"


# --- W1: explicit workspace-writer predicate and serialization ----------------------------

def test_workspace_writer_predicate_is_explicit_and_excludes_desktop_write_risk() -> None:
    assert WORKSPACE_MUTATION_TOOLS == frozenset({"write", "edit", "str_replace", "delete"})
    for tool in ("write", "edit", "str_replace", "delete"):
        assert is_workspace_writer(frozenset({tool, "finish"}))
    assert is_workspace_writer(frozenset({"read", "edit"}))
    excluded = (
        "read", "grep", "search_text", "browser_open", "browser_click", "browser_type",
        "mcp_call", "plan_write", "plan_split", "plan_run", "run_background", "stop_background",
        "todo_write", "spawn", "wait_children", "custom_plugin_writer", "patch",
    )
    for tool in excluded:
        assert tool not in WORKSPACE_MUTATION_TOOLS
        assert not is_workspace_writer(frozenset({tool, "finish", "jev_ask"}))
    assert not is_workspace_writer(frozenset())


def _writer_role(tmp_path: Path, tool: str) -> tuple[SubagentRegistry, str]:
    base = tmp_path / f"reg-{tool.replace('_', '-')}"
    base.mkdir(parents=True, exist_ok=True)
    name = f"writer-{tool.replace('_', '-')}"
    return _registry(base, (name, "Пиши в workspace.", {
        "read_only": "false", "spawnable": "true", "output": "summary",
        "tools": f"[read, {tool}]",
    })), name


@pytest.mark.parametrize("tool", ["edit", "str_replace", "delete"])
def test_workspace_writer_background_shared_refused_before_any_allocation_effect(
        tmp_path: Path, tool: str) -> None:
    registry, role = _writer_role(tmp_path, tool)
    parent = frozenset(ROLES["lead"]) | {"str_replace", "delete"}
    calls: list[str] = []
    events: list[tuple[str, dict]] = []
    recipes = tmp_path / f"absent-recipes-{tool}"
    mgr = ChildManager(
        lambda cid, role, goal, depth, rights, **kw: calls.append(cid),  # type: ignore[arg-type]
        Limits(),
        depth=0,
        parent_rights=parent,
        registry=registry,
        recipe_dir=recipes,
        owner_session_id="sess-bg-guard",
        on_child_event=lambda name, payload: events.append((name, payload)),
    )
    with pytest.raises(ToolError, match="фоновая писательская роль"):
        mgr.spawn(role, "пиши", background=True, task_id="bg-task")
    assert calls == [] and events == []
    assert mgr._counter == 0 and mgr._spawn_attempts == 0 and mgr._spawns_since_wait == 0
    assert mgr._pending == [] and mgr._live == set() and mgr._background_threads == {}
    assert all(mapping == {} for mapping in (
        mgr._child_limits, mgr._child_models, mgr._child_worktrees, mgr._child_tasks,
        mgr._child_resume, mgr._child_recipes, mgr._child_spawn, mgr._child_rights, mgr._child_mcp,
    ))
    assert not recipes.exists()
    assert mgr.wait_children() == "детей нет"
    assert calls == [] and events == []


@pytest.mark.parametrize("tool", ["edit", "str_replace", "delete"])
def test_shared_foreground_workspace_writer_serializes_with_blocking_runner(
        tmp_path: Path, tool: str) -> None:
    if tool == "edit":
        registry = None
        role = "coder"
        spawn_kwargs: dict = {"requested_tools": ["edit"]}
    else:
        registry, role = _writer_role(tmp_path, tool)
        spawn_kwargs = {}
    parent = frozenset(ROLES["lead"]) | {"str_replace", "delete"}
    started = threading.Event()
    release = threading.Event()
    second = threading.Event()
    threads: dict[str, threading.Thread] = {}

    def runner(cid, role, goal, depth, rights, **kw):
        threads[cid] = threading.current_thread()
        if cid == "root.1":
            started.set()
            assert release.wait(timeout=5)
        else:
            second.set()
        return ChildReport(cid, role, "ok", False, "finish")

    mgr = ChildManager(runner, Limits(), depth=0, parent_rights=parent, registry=registry)
    mgr.spawn(role, "write foreground", **spawn_kwargs)
    mgr.spawn("researcher", "read foreground")
    worker = threading.Thread(target=mgr.wait_children, name="wait-worker", daemon=True)
    worker.start()
    try:
        assert started.wait(timeout=3)
        assert not second.wait(timeout=0.3), "non-write shared writer was not serialized"
    finally:
        release.set()
        worker.join(timeout=5)
    assert not worker.is_alive()
    assert threads["root.1"] is worker
    assert "root.2" in threads and threads["root.2"] is not worker
    assert set(mgr._results) == {"root.1", "root.2"}


def test_background_shared_non_writer_tools_include_browser_mcp_plan_and_custom_plugin(tmp_path: Path) -> None:
    base = tmp_path / "reg-nonwriter"
    base.mkdir()
    tools = ("[read, browser_click, browser_type, mcp_call, plan_write, plan_split, plan_run, "
             "custom_plugin_action]")
    registry = _registry(base, ("plugin-reader", "Читай и планируй.", {
        "read_only": "false", "spawnable": "true", "output": "summary", "tools": tools,
    }))
    parent = frozenset(ROLES["lead"]) | {
        "browser_click", "browser_type", "mcp_call", "plan_write", "plan_split", "plan_run",
        "custom_plugin_action",
    }
    seen: list[frozenset[str]] = []

    def runner(cid, role, goal, depth, rights, **kw):
        seen.append(rights)
        return ChildReport(cid, role, "ok", False, "finish")

    mgr = ChildManager(runner, Limits(), depth=0, parent_rights=parent, registry=registry)
    text = mgr.spawn("plugin-reader", "read only bg", background=True)
    assert "root.1" in text and "background-result" in text
    out = mgr.wait_children()
    assert "root.1" in out and len(seen) == 1
    assert {"browser_click", "browser_type", "mcp_call", "plan_write", "plan_split", "plan_run",
            "custom_plugin_action"} <= seen[0]
    assert not (seen[0] & WORKSPACE_MUTATION_TOOLS)


def test_strict_non_git_background_edit_only_refuses_before_degrade(tmp_path: Path) -> None:
    from sqwidix.loop import Deps, _build
    from sqwidix.session import Session

    cfg = make_config(tmp_path)
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True)
    calls: list[str] = []

    def script(messages):
        calls.append("model")
        return act("finish", summary="ok")

    deps = Deps(model=FakeModel(script), approval_mode="ultra", out=lambda _: None)
    session = Session(Path(cfg.session.dir), "s-loop-edit").create()
    loop = _build(cfg, deps, session)
    with pytest.raises(ToolError, match="фоновая писательская роль"):
        loop._run_child(
            "root.1", "coder", "пиши", 1, frozenset({"edit", "finish", "jev_ask"}),
            strict_worktree=True, background=True, isolation_note="shared разрешён",
        )
    assert calls == []
    assert not (ws / "child.txt").exists()
    steps = _steps(cfg, "s-loop-edit")
    failed = [row for row in steps if row.get("kind") == "child_isolation_failed"]
    assert failed and failed[0]["error"] == "background_writer_requires_worktree"
    assert failed[0]["fallback"] is None and failed[0]["child_id"] == "root.1"
    assert not any(row.get("kind") == "child_isolation_degraded" for row in steps)
    assert not any(row.get("agent") == "root.1" for row in steps)


def test_strict_git_worktree_failure_background_edit_only_refuses_without_shared_fallback(tmp_path: Path) -> None:
    from sqwidix.loop import Deps, _build
    from sqwidix.session import Session

    cfg = make_config(tmp_path)
    ws = Path(cfg.workspace.root)
    _git_workspace(ws)
    sid = "s-loop-edit-git"
    _force_worktree_branch_conflict(cfg, ws, sid)
    calls: list[str] = []

    def script(messages):
        calls.append("model")
        return act("finish", summary="ok")

    deps = Deps(model=FakeModel(script), approval_mode="ultra", out=lambda _: None)
    session = Session(Path(cfg.session.dir), sid).create()
    loop = _build(cfg, deps, session)
    with pytest.raises(ToolError, match="фоновая писательская роль"):
        loop._run_child(
            "root.1", "coder", "пиши", 1, frozenset({"edit", "finish", "jev_ask"}),
            strict_worktree=True, background=True, isolation_note="shared разрешён",
        )
    assert calls == []
    steps = _steps(cfg, sid)
    failed = [row for row in steps if row.get("kind") == "child_isolation_failed"]
    assert failed and failed[0]["error"] == "background_writer_requires_worktree"
    assert failed[0]["fallback"] is None
    assert not any(row.get("kind") == "child_isolation_degraded" for row in steps)
    assert not any(row.get("agent") == "root.1" for row in steps)
