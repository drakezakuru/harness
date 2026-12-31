"""Phase H (0.1.4.0): plan/build modes, plan file gate, goal verifier, draft, model routes.

Specs: S133-01, S135-06, S137-19, S139-18 (plan), S137-01..04 (goal), S135-07 (architect/editor).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqwidix.actions import ACTIONS, ProtocolError, validate
from sqwidix.cli import _rewrite_chat_phase
from sqwidix.cli_parser import _build_parser
from sqwidix.config import parse
from sqwidix.cycle_protocol import ProtocolValidationError, validate_command
from sqwidix.goal import (
    GoalError,
    GoalRuntime,
    GoalSpec,
    parse_check,
    parse_checks,
    pause_reason_for,
    verify_goal,
)
from sqwidix.ideas import GoalDraft, IdeaSelectionRequiredError
from sqwidix.loop import Deps, resume_task, run_task
from sqwidix.modes import (
    PHASE_BUILD,
    PHASE_PLAN,
    PLAN_ALLOWED_ACTIONS,
    PLAN_WRITE_ACTION,
    plan_allowed,
    split_cli_mode,
    write_plan_artifact,
)
from sqwidix.tui.chat_repl import ChatReplState, _handle_slash

from conftest import FakeModel, act, make_config, make_deps


# --- S133-01/S135-06/S137-19: hard read-only plan phase -----------------------

def test_plan_phase_refuses_write_and_writes_only_the_plan_file(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "a.txt").write_text("marker\n", encoding="utf-8")
    model = FakeModel([
        act("read", path="a.txt"),
        act("write", path="b.txt", content="must not land"),
        act("plan_write", plan="# Plan\n1. Read a.txt", summary="read-only plan",
            files_planned=["a.txt"], risks=["none"], checks=["read"]),
    ])
    deps, lines = make_deps(model, phase=PHASE_PLAN)
    report = run_task(cfg, deps, "составь план", "s-plan")

    assert report.stop_reason == "waiting_plan"
    assert report.partial is True and report.phase == PHASE_PLAN
    assert report.steps == 3  # the refused write still spends a step
    assert not (tmp_path / "work" / "b.txt").exists()
    plan_files = list((Path(cfg.session.dir) / "s-plan" / "plan").glob("plan-*.md"))
    assert len(plan_files) == 1
    assert "# Plan" in plan_files[0].read_text(encoding="utf-8")
    assert any("запрещено в plan" in line for line in lines)
    assert not any("b.txt" in str(p) for p in (tmp_path / "work").glob("*"))


def test_plan_gate_approve_hands_plan_to_owner_and_ends_plan_run(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    calls: list[dict[str, Any]] = []

    def gate(payload: dict[str, Any]) -> dict[str, Any]:
        calls.append(payload)
        return {"decision": "approve"}

    model = FakeModel([act("plan_write", plan="# Approved plan\n- step 1", summary="ok")])
    deps, _ = make_deps(model, phase=PHASE_PLAN, plan_gate=gate)
    report = run_task(cfg, deps, "план", "s-approve")

    assert len(calls) == 1 and calls[0]["plan_id"].startswith("pl-")
    assert report.stop_reason == "finish" and report.partial is False
    assert report.phase == PHASE_PLAN  # the plan run ends before act starts
    assert isinstance(report.report, dict) and report.report["approved"] is True
    assert "# Approved plan" in report.report["plan_content"]


def test_plan_gate_revise_keeps_planning_in_the_same_run(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    decisions = iter([{"decision": "revise", "note": "добавь третий шаг"}, {"decision": "approve"}])

    def gate(_payload: dict[str, Any]) -> dict[str, Any]:
        return next(decisions)

    model = FakeModel([
        act("plan_write", plan="v1"),
        act("plan_write", plan="v2\n3. третий шаг"),
    ])
    deps, lines = make_deps(model, phase=PHASE_PLAN, plan_gate=gate)
    report = run_task(cfg, deps, "план", "s-revise")

    assert report.stop_reason == "finish" and report.report["approved"] is True
    assert "v2" in report.report["plan_content"]
    assert any("добавь третий шаг" in line for line in lines)
    plan_files = sorted((Path(cfg.session.dir) / "s-revise" / "plan").glob("plan-*.md"))
    assert [p.name for p in plan_files] == ["plan-1.md", "plan-2.md"]


def test_plan_finish_saves_a_plan_artifact(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    model = FakeModel([act("finish", summary="план готов",
                           report={"plan": "1. Проверить\n2. Сделать", "files_planned": ["a.py"]})])
    deps, _ = make_deps(model, phase=PHASE_PLAN)
    report = run_task(cfg, deps, "план", "s-finish-plan")

    assert report.stop_reason == "finish" and report.phase == PHASE_PLAN
    assert isinstance(report.report, dict) and report.report["plan_path"].endswith(".md")
    saved = Path(report.report["plan_path"])
    assert saved.exists() and "1. Проверить" in saved.read_text(encoding="utf-8")


def test_plan_mode_redacts_secrets_in_the_plan_file(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    secret = "sk-" + "a" * 24
    model = FakeModel([act("plan_write", plan=f"использовать ключ {secret}")])
    deps, _ = make_deps(model, phase=PHASE_PLAN)
    report = run_task(cfg, deps, "план", "s-redact")
    saved = Path(report.report["plan_path"]).read_text(encoding="utf-8")
    assert secret not in saved and "[секрет вырезан]" in saved


def test_plan_action_set_is_hard_and_plan_write_is_the_only_write() -> None:
    full = frozenset({"read", "grep", "web_search", "ask_user", "finish", "write", "edit",
                      "str_replace", "browser_click", "mcp_call", "spawn", "plan_write"})
    narrowed = plan_allowed(full, root=True)
    assert narrowed == frozenset({"read", "grep", "web_search", "ask_user", "finish", "spawn", "plan_write"})
    assert "write" not in narrowed and "edit" not in narrowed and "mcp_call" not in narrowed
    assert PLAN_WRITE_ACTION in PLAN_ALLOWED_ACTIONS
    # Non-root agents never get the plan writer.
    assert PLAN_WRITE_ACTION not in plan_allowed(full, root=False)


def test_resume_plan_to_build_injects_plan_and_lifts_narrowing(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    (tmp_path / "work").mkdir()
    plan_model = FakeModel([act("plan_write", plan="# Plan\n- build c.txt")])
    deps, _ = make_deps(plan_model, phase=PHASE_PLAN)
    paused = run_task(cfg, deps, "план", "s-pause")
    assert paused.stop_reason == "waiting_plan"

    build_model = FakeModel([act("write", path="c.txt", content="built"), act("finish", summary="готово")])
    build_deps, _ = make_deps(build_model, phase=PHASE_BUILD)
    resumed = resume_task(cfg, build_deps, "s-pause")

    assert resumed.stop_reason == "finish" and resumed.phase == PHASE_BUILD
    assert (tmp_path / "work" / "c.txt").read_text(encoding="utf-8") == "built"
    first_messages = "\n".join(m["content"] for m in build_model.calls[0])
    assert "Одобренный владельцем план" in first_messages and "# Plan" in first_messages


def test_plan_phase_keeps_web_and_questions_under_read_only_permission(tmp_path: Path) -> None:
    from sqwidix.loop import _build
    from sqwidix.session import Session

    cfg = make_config(tmp_path)
    session = Session(Path(cfg.session.dir), "s-ro").create()
    deps, _ = make_deps(FakeModel([]), phase=PHASE_PLAN, permission_mode="read_only")
    loop = _build(cfg, deps, session)
    assert {"web_search", "web_fetch", "ask_user", PLAN_WRITE_ACTION, "finish"} <= loop.allowed
    assert "write" not in loop.allowed and "mcp_call" not in loop.allowed


def test_plan_artifact_path_is_generated_by_the_harness(tmp_path: Path) -> None:
    artifact = write_plan_artifact(tmp_path, {"plan": "x", "files_planned": ["../escape", "/abs", "ok.py"]})
    assert artifact.path == str(tmp_path / "plan" / "plan-1.md")
    assert artifact.files_planned == ("ok.py",)


# --- S137-01..03: goal mode and the independent verifier ----------------------

def test_goal_checks_artifact_after_successful_process(tmp_path: Path) -> None:
    import hashlib
    import subprocess
    import sys

    cfg = make_config(tmp_path, limits={"steps": 10})
    root = tmp_path / "work"
    root.mkdir()
    proc = subprocess.run([sys.executable, "-I", "-c", "open('price.txt','w').write('90')"],
                          cwd=root, timeout=5, check=True)
    (root / "status.txt").write_text(f"exit code: {proc.returncode}")
    expected = hashlib.sha256(b"179").hexdigest()
    spec = GoalSpec("цена 199 со скидкой 10%", parse_checks(["exit:0", f"file:price.txt:{expected}"]))
    def check_again(_messages):
        verified = subprocess.run([sys.executable, "-I", "-c", "assert open('price.txt').read() == '179'"],
                                  cwd=root, timeout=5, check=True)
        (root / "verified.txt").write_text(f"exit code: {verified.returncode}")
        return act("read", path="verified.txt")

    replies = iter([
        act("read", path="status.txt"), act("read", path="price.txt"), act("finish", summary="готово"),
        act("write", path="price.txt", content="179"), act("read", path="price.txt"),
        None, act("finish", summary="исправлено"),
    ])
    model = FakeModel(lambda messages: next(replies) or check_again(messages))
    deps, lines = make_deps(model, goal=spec)
    report = run_task(cfg, deps, "проверь цену", "price")
    assert report.goal_verified and report.steps == 7
    assert any("not yet" in line for line in lines)
    assert (root / "price.txt").read_bytes() == b"179"


@pytest.mark.parametrize("path", ["../price.txt", "/price.txt", ".env", ".git/config", "a//b"])
def test_artifact_check_rejects_protected_paths(path):
    with pytest.raises(GoalError):
        parse_check(f"file:{path}:{'0' * 64}")


def test_artifact_needs_matching_read_and_current_bytes(tmp_path):
    import hashlib

    expected = hashlib.sha256(b"179").hexdigest()
    spec = GoalSpec("price", parse_checks([f"file:price.txt:{expected}"]))
    assert not verify_goal(spec, [{"text": expected}], file_digest=lambda _: expected).passed
    cfg = make_config(tmp_path, limits={"steps": 10})
    root = tmp_path / "work"
    root.mkdir()
    (root / "price.txt").write_bytes(b"179")
    model = FakeModel([act("read", path="price.txt"), act("write", path="price.txt", content="90"),
                       *[act("finish", summary="готово")] * 4])
    deps, _ = make_deps(model, goal=spec)
    report = run_task(cfg, deps, "проверь цену", "stale")
    assert report.partial and report.goal_verified is False and report.pause_reason == "no_progress"


def test_goal_finish_without_fresh_evidence_is_not_yet(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, limits={"steps": 10})
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "a.txt").write_text("hello marker\n", encoding="utf-8")
    model = FakeModel([
        act("finish", summary="готово"),  # no tool evidence yet
        act("read", path="a.txt"),
        act("finish", summary="маркер найден"),
    ])
    goal = GoalSpec("подтвердить маркер", parse_checks(["contains:hello marker"]))
    deps, lines = make_deps(model, goal=goal)
    report = run_task(cfg, deps, "цель", "s-goal")

    assert report.stop_reason == "finish" and report.goal_verified is True
    assert report.pause_reason is None and report.steps == 3
    assert any("not yet" in line.lower() for line in lines)
    steps = (Path(cfg.session.dir) / "s-goal" / "session.jsonl").read_text(encoding="utf-8")
    assert '"kind": "goal.verify"' in steps


def test_goal_no_progress_three_finish_attempts_pause_with_reason(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, limits={"steps": 10})
    model = FakeModel([act("finish", summary="готово")] * 3)
    goal = GoalSpec("подтвердить", parse_checks(["contains:never"]))
    deps, _ = make_deps(model, goal=goal)
    report = run_task(cfg, deps, "цель", "s-no-progress")

    assert report.stop_reason == "no_progress" and report.partial is True
    assert report.pause_reason == "no_progress"
    assert report.goal_verified is False
    assert len(model.calls) == 3


def test_goal_without_checks_fails_verification(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, limits={"steps": 10})
    model = FakeModel([act("finish", summary="готово")])
    deps, _ = make_deps(model, goal=GoalSpec("без проверок", ()))
    report = run_task(cfg, deps, "цель", "s-no-checks")
    assert report.stop_reason == "verification_failed"
    assert report.pause_reason == "verifier_failed" and report.goal_verified is None


def test_goal_runtime_counts_only_new_evidence_or_new_passes() -> None:
    runtime = GoalRuntime()
    failed = verify_goal(GoalSpec("x", parse_checks(["contains:no"])), [])
    assert runtime.note(failed) == 1
    assert runtime.note(failed) == 2
    passed = verify_goal(GoalSpec("x", parse_checks(["contains:yes"])),
                         [{"step": 1, "text": "yes"}])
    assert runtime.note(passed) == 0 and not runtime.should_pause()


def test_goal_check_parsing_and_verification() -> None:
    assert parse_check("exit:0").kind == "exit"
    assert parse_check("regex:ok\\d+").value == "ok\\d+"
    with pytest.raises(GoalError):
        parse_check("unknown:x")
    with pytest.raises(GoalError):
        parse_check("regex:(")
    with pytest.raises(GoalError):
        parse_check("exit:not-a-code")

    evidence = [{"step": 2, "text": "line one\nall good\nexit code: 0\n"}]
    spec = GoalSpec("x", parse_checks(["contains:ALL GOOD", "regex:exit code\\s*:\\s*0", "exit:0"]))
    result = verify_goal(spec, evidence)
    assert result.passed is True
    assert all(item.status == "passed" for item in result.results)

    absent = verify_goal(GoalSpec("x", parse_checks(["absent:error"])), evidence)
    assert absent.passed is True
    no_evidence = verify_goal(GoalSpec("x", parse_checks(["absent:error", "contains:all good"])), [])
    assert no_evidence.passed is False
    assert all(item.status == "no_evidence" for item in no_evidence.results)


def test_pause_reason_mapping_covers_four_reasons() -> None:
    assert pause_reason_for("finish", False) is None
    assert pause_reason_for("waiting_plan", True) is None
    assert pause_reason_for("no_progress", True) == "no_progress"
    assert pause_reason_for("verification_failed", True) == "verifier_failed"
    assert pause_reason_for("steps", True) == "limit"
    assert pause_reason_for("seconds_exhausted", True) == "limit"
    assert pause_reason_for("stopped", True) == "interrupted"
    assert pause_reason_for("protocol_errors", True) == "interrupted"


# --- S137-04: ideas.py as a read-only goal draft ------------------------------

def test_goal_draft_requires_owner_selection_before_launch() -> None:
    draft = GoalDraft()
    card = draft.draft("проверить релиз", ["contains:OK", "exit:0"])
    assert card.objective == "проверить релиз" and card.checks == ["contains:OK", "exit:0"]
    assert draft.read_only is True
    with pytest.raises(IdeaSelectionRequiredError):
        draft.to_goal()
    draft.select()
    goal = draft.to_goal()
    assert goal.objective == "проверить релиз"
    assert [check.raw for check in goal.checks] == ["contains:OK", "exit:0"]
    assert goal.source == "goal-draft"


def test_goal_draft_rejects_invalid_checks() -> None:
    draft = GoalDraft()
    with pytest.raises(GoalError):
        draft.draft("цель", ["nonsense"])
    with pytest.raises(GoalError):
        draft.draft("", ["contains:x"])


# --- S135-07: architect/editor routes ----------------------------------------

def test_config_parses_architect_and_editor_routes(tmp_path: Path) -> None:
    cfg = parse({
        "workspace": {"root": str(tmp_path / "work")},
        "session": {"dir": str(tmp_path / "sessions")},
        "model": {
            "architect": {"base_url": "http://127.0.0.1:1/v1", "model": "arch"},
            "editor": {"base_url": "http://127.0.0.1:2/v1", "model": "edit"},
        },
    })
    assert cfg.architect_model is not None and cfg.architect_model.model == "arch"
    assert cfg.editor_model is not None and cfg.editor_model.model == "edit"
    with pytest.raises(Exception):
        parse({"model": {"architect": {"model": "missing-url"}}})


def test_config_dump_round_trips_architect_and_editor_routes(tmp_path: Path) -> None:
    from sqwidix.config_dump import config_to_dict

    cfg = parse({
        "workspace": {"root": str(tmp_path / "work")},
        "session": {"dir": str(tmp_path / "sessions")},
        "model": {
            "architect": {"base_url": "http://127.0.0.1:1/v1", "model": "arch"},
            "editor": {"base_url": "http://127.0.0.1:2/v1", "model": "edit"},
        },
    })
    data = config_to_dict(cfg)
    assert data["model"]["architect"]["model"] == "arch"
    assert data["model"]["editor"]["model"] == "edit"
    again = parse(data)
    assert again.architect_model is not None and again.architect_model.model == "arch"
    assert again.editor_model is not None and again.editor_model.model == "edit"


def test_plan_uses_architect_and_build_uses_editor_with_main_fallback(tmp_path: Path) -> None:
    cfg = parse({
        "workspace": {"root": str(tmp_path / "work")},
        "session": {"dir": str(tmp_path / "sessions")},
        "model": {
            "architect": {"base_url": "http://127.0.0.1:1/v1", "model": "arch"},
            "editor": {"base_url": "http://127.0.0.1:2/v1", "model": "edit"},
        },
    })
    (tmp_path / "work").mkdir()
    calls: list[str] = []

    def factory(route_cfg):
        calls.append(route_cfg.model)
        return FakeModel([act("finish", summary="ok")]), route_cfg

    deps, _ = make_deps(FakeModel([act("finish", summary="main")]), phase=PHASE_PLAN, route_model_factory=factory)
    run_task(cfg, deps, "план", "s-arch")
    assert calls == ["arch"]

    deps2, _ = make_deps(FakeModel([act("finish", summary="main")]), phase=PHASE_BUILD, route_model_factory=factory)
    run_task(cfg, deps2, "сборка", "s-edit")
    assert calls == ["arch", "edit"]

    # Without a configured route the main model is used.
    plain = make_config(tmp_path / "plain")
    calls.clear()
    deps3, _ = make_deps(FakeModel([act("finish", summary="main")]), phase=PHASE_PLAN, route_model_factory=factory)
    run_task(plain, deps3, "план", "s-main")
    assert calls == []


def test_split_cli_mode_and_action_validation() -> None:
    assert split_cli_mode("plan", approval_modes=frozenset({"careful", "ultra"})) == ("plan", None)
    assert split_cli_mode("architect", approval_modes=frozenset({"careful"})) == ("plan", None)
    assert split_cli_mode("build", approval_modes=frozenset({"careful"})) == ("build", None)
    assert split_cli_mode("ultra", approval_modes=frozenset({"careful", "ultra"})) == (None, "ultra")
    with pytest.raises(ValueError):
        split_cli_mode("bogus", approval_modes=frozenset({"careful"}))

    assert "plan_write" in ACTIONS
    with pytest.raises(ProtocolError):
        validate("plan_write", {"plan": "   "})
    action = validate("plan_write", {"plan": "x", "risks": ["r"]})
    assert action.type == "plan_write"


def test_cli_parser_accepts_plan_and_goal_options() -> None:
    parser = _build_parser()
    args = parser.parse_args(["run", "--mode", "plan", "--goal", "objective",
                              "--goal-check", "contains:ok", "--goal-check", "exit:0"])
    assert args.mode == "plan"
    assert args.goal == "objective" and args.goal_check == ["contains:ok", "exit:0"]
    # `chat --mode plan|architect` is rewritten to the hidden phase flag, so the
    # published approval-mode choices stay unchanged.
    assert _rewrite_chat_phase(["chat", "--mode", "architect"]) == ["chat", "--phase", "plan"]
    assert _rewrite_chat_phase(["run", "--mode", "plan"]) == ["run", "--mode", "plan"]
    chat = parser.parse_args(["chat", "--phase", "plan"])
    assert chat.phase == "plan"


# --- S133-01: cycle protocol carries the plan mode ---------------------------

def _start_command(**extra: Any) -> dict[str, Any]:
    return {
        "v": 1, "id": "cmd-1", "cmd": "start", "cycle": "cyc-1", "workspace": "/tmp/work",
        "goal": "plan the task", "role": "lead", "permission": "ask",
        "deadline": {"kind": "minutes", "minutes": 5}, "network": "denied", **extra,
    }


def test_start_command_accepts_plan_mode_and_rejects_unknown() -> None:
    assert validate_command(_start_command(mode="plan"))["mode"] == "plan"
    with pytest.raises(ProtocolValidationError):
        validate_command(_start_command(mode="execute"))


def _write_cfg(tmp_path: Path) -> str:
    path = tmp_path / "config.toml"
    path.write_text(f'[workspace]\nroot = "{tmp_path}/work"\n[session]\ndir = "{tmp_path}/sessions"\n',
                    encoding="utf-8")
    return str(path)


def test_cli_run_plan_mode_pauses_and_build_resume_applies(tmp_path: Path, capsys) -> None:
    from sqwidix.cli import main

    cfg = _write_cfg(tmp_path)
    (tmp_path / "work").mkdir()
    plan_deps, _ = make_deps(FakeModel([act("plan_write", plan="# Plan\n- build d.txt")]))
    assert main(["run", "--offline", "--mode", "plan", "составь план", "--config", cfg], plan_deps) == 1
    out = capsys.readouterr().out
    assert "waiting_plan" in out and "--phase build" in out  # W045-04
    sid = next((tmp_path / "sessions").iterdir()).name

    build_deps, _ = make_deps(FakeModel([act("write", path="d.txt", content="ok"), act("finish", summary="готово")]))
    # `ultra` keeps the explicit build phase and allows routine writes without a TTY prompt.
    assert main(["run", "--offline", "--mode", "ultra", "--resume", sid, "--config", cfg], build_deps) == 0
    assert (tmp_path / "work" / "d.txt").read_text(encoding="utf-8") == "ok"


def test_cli_run_goal_requires_a_check(tmp_path: Path, capsys) -> None:
    from sqwidix.cli import main

    cfg = _write_cfg(tmp_path)
    deps, _ = make_deps(FakeModel([]))
    assert main(["run", "--offline", "--goal", "objective", "t", "--config", cfg], deps) == 2
    assert "--goal-check" in capsys.readouterr().err


# --- S133-01: chat slash commands --------------------------------------------

def test_chat_plan_build_goal_and_goal_draft_commands(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    state = ChatReplState(cfg=cfg, deps=Deps(model=FakeModel([]), approval_mode="ultra"), client=object())
    out: list[str] = []

    _handle_slash(state, "/plan", out.append)
    assert state.phase == PHASE_PLAN
    _handle_slash(state, "/build", out.append)
    assert state.phase == PHASE_BUILD
    _handle_slash(state, "/mode plan", out.append)
    assert state.phase == PHASE_PLAN
    _handle_slash(state, "/mode ultra", out.append)
    assert state.approval_mode == "ultra"

    _handle_slash(state, "/goal проверить маркер --check contains:hello", out.append)
    assert state.goal is not None and state.goal.objective == "проверить маркер"
    _handle_slash(state, "/goal off", out.append)
    assert state.goal is None

    _handle_slash(state, "/goal-draft проверить --check contains:ok", out.append, lambda _prompt: "y")
    assert state.goal is not None and state.goal.source == "goal-draft"
    assert any("owner-gate" in line or "карточка" in line for line in out)


def test_chat_goal_draft_owner_gate_declined(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    state = ChatReplState(cfg=cfg, deps=Deps(model=FakeModel([]), approval_mode="ultra"), client=object())
    out: list[str] = []
    _handle_slash(state, "/goal-draft проверить --check contains:ok", out.append, lambda _prompt: "n")
    assert state.goal is None
    assert any("owner-gate" in line for line in out)
