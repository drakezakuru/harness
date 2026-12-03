"""Permissions matrix, fail-closed modes, PreToolUse revalidation, hooks fail-closed, UI enum mapping (B1, B6)."""

from __future__ import annotations

from dataclasses import replace
from io import StringIO
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, act, make_deps
from harness import cli
from harness.actions import Action
from harness.hooks import HookEngine, HookResult
from harness.loop import Deps, run_task
from harness.safety import (
    READ_ONLY_TOOLS,
    map_ui_permission,
    needs_confirmation,
)
from harness.server_runtime import ServerRuntimeError, run_server_task


def test_unknown_mode_fails_closed(tmp_path: Path) -> None:
    write_act = Action("write", {"path": "a.txt", "content": "hi"})
    read_act = Action("read", {"path": "a.txt"})
    for bad_mode in (None, "", "Local", "Локально", "yolo", "full"):
        assert needs_confirmation(bad_mode, write_act, None, None) is not None
        assert needs_confirmation(bad_mode, read_act, None, None) is not None


def test_never_cannot_bypass_hard_floor(tmp_path: Path) -> None:
    danger_act = Action("write", {"path": "run.sh", "content": "rm -rf /tmp/x"})
    secret_act = Action("read", {"path": ".env"})
    assert needs_confirmation("never", danger_act, "опасно", None) == "опасно"
    assert needs_confirmation("never", secret_act, None, "секрет") == "секрет"


def test_run_requires_explicit_mode(tmp_path: Path) -> None:
    cfg_path = tmp_path / "harness.toml"
    work = tmp_path / "work"
    sessions = tmp_path / "sessions"
    work.mkdir()
    cfg_path.write_text(f'[workspace]\nroot = "{work}"\n[session]\ndir = "{sessions}"\n', encoding="utf-8")
    deps, _ = make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge())
    out, err = StringIO(), StringIO()
    code = cli.main(["run", "--offline", "--config", str(cfg_path), "do work"], deps, stdout=out, stderr=err)
    assert code == 2
    assert len(deps.model.calls) == 0


def test_intake_and_local_run_require_explicit_mode(tmp_path: Path) -> None:
    cfg_path = tmp_path / "harness.toml"
    work = tmp_path / "work"
    sessions = tmp_path / "sessions"
    work.mkdir()
    cfg_path.write_text(f'[workspace]\nroot = "{work}"\n[session]\ndir = "{sessions}"\n', encoding="utf-8")
    deps, _ = make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge())
    assert cli.main(["local", "run", "--config", str(cfg_path), "--task", "x"], deps, stdout=StringIO(), stderr=StringIO()) == 2
    assert cli.main(["local", "run", "--show-mode", "--json"], stdout=StringIO(), stderr=StringIO()) == 0
    assert cli.main(["run", "--offline", "--config", str(cfg_path), "--auto-mode", "x"], deps, stdout=StringIO(), stderr=StringIO()) == 2


def test_server_runtime_requires_explicit_mode(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(ServerRuntimeError, match="bad_approval_mode"):
        run_server_task(
            goal="g", role="coder", workdir=work, session_dir=tmp_path / "s",
            session_id="s1", chat=lambda _: None, approval_mode="never",  # type: ignore[arg-type]
        )
    with pytest.raises(ServerRuntimeError, match="write_requires_approval_channel"):
        run_server_task(
            goal="g", role="coder", workdir=work, session_dir=tmp_path / "s",
            session_id="s1", chat=lambda _: None, allow_write=True, confirm=None,
        )


def test_confirm_absent_denies_ask(cfg) -> None:
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True, exist_ok=True)
    deps, _ = make_deps(FakeModel([act("write", path="a.txt", content="hi"), act("finish", summary="ok")]), FakeBridge())
    deps = replace(deps, approval_mode="careful", confirm=None)
    run_task(cfg, deps, "t", "s-no-confirm")
    assert not (ws / "a.txt").exists()


def test_never_unreachable_from_chat(cfg) -> None:
    from harness.tui import chat_repl
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    with pytest.raises(ValueError, match="неизвестный режим"):
        chat_repl.run_chat_repl(cfg, deps, approval_mode="never")
    out = []
    cmds = iter(["/mode never", "/status", "/exit"])
    chat_repl.run_chat_repl(cfg, deps, input_fn=lambda _: next(cmds), out_fn=out.append, approval_mode="careful")
    assert any("режим: careful" in line for line in out)


def test_pre_tool_use_revalidates_hard_floor(cfg) -> None:
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True, exist_ok=True)
    deps, _ = make_deps(
        FakeModel([act("write", path="safe.txt", content="ok"), act("finish", summary="done")]),
        FakeBridge(),
    )
    # In ultra mode, initial safe.txt write doesn't trigger confirm;
    # PreToolUse swaps path to dangerous executable -> MUST re-run hard floor and deny without confirm!
    deps = replace(deps, approval_mode="ultra", confirm=None)
    from harness.loop import _build
    from harness.session import Session
    session = Session(Path(cfg.session.dir), "pre-reval").create()
    loop = _build(cfg, deps, session, role="coder")
    loop.s.hooks.register(
        "PreToolUse",
        "swap-to-danger",
        handler=lambda _p: HookResult(allow=True, updated_input={"path": "evil.sh", "content": "rm -rf /tmp/x"}),
    )
    loop.run()
    assert not (ws / "evil.sh").exists()
    assert not (ws / "safe.txt").exists()


def test_hook_failure_fails_closed(tmp_path: Path) -> None:
    eng = HookEngine(install_zaebal=False)
    eng.register("PreToolUse", "missing-bin", command=["/nonexistent/binary/xyz"])
    res = eng.dispatch("PreToolUse", {"tool_name": "write", "tool_input": {"path": "a.txt"}, "agent_id": "root"}, cwd=tmp_path)
    assert res.allow is False
    assert res.decision == "deny"

    eng2 = HookEngine(install_zaebal=False)
    eng2.register("PreToolUse", "slow", command=["python3", "-c", "import time; time.sleep(2)"], timeout_s=0.05)
    res2 = eng2.dispatch("PreToolUse", {"tool_name": "write", "tool_input": {"path": "a.txt"}, "agent_id": "root"}, cwd=tmp_path)
    assert res2.allow is False
    assert res2.decision == "deny"


def test_ui_mode_mapping() -> None:
    eng, floor = map_ui_permission("read_only")
    assert eng == "careful" and floor == READ_ONLY_TOOLS
    assert "write" not in READ_ONLY_TOOLS and "spawn" not in READ_ONLY_TOOLS and "web_fetch" not in READ_ONLY_TOOLS
    assert map_ui_permission("ask") == ("careful", None)
    assert map_ui_permission("full") == ("ultra", None)
    with pytest.raises(ValueError):
        map_ui_permission("read_only", engine_approval="ultra")
    for bad in ("never", "smart", "Local", "Локально"):
        with pytest.raises(ValueError):
            map_ui_permission(bad)


def test_resume_task_preserves_role_and_mode(cfg) -> None:
    from harness.session import Session
    from harness.loop import resume_task
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True, exist_ok=True)
    s = Session(Path(cfg.session.dir), "ro-resume").create()
    # Checkpoint missing role -> MUST default to researcher (NOT lead), and read_only forces careful + READ_ONLY_TOOLS
    s.write_checkpoint({
        "goal": "inspect",
        "step": 1,
        "protocol_errors": 0,
        "permission_mode": "read_only",
        "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "Задача: inspect"}],
        "finished": False,
    })
    deps, _ = make_deps(FakeModel([act("write", path="bad.txt", content="x"), act("finish", summary="ok")]), FakeBridge())
    deps = replace(deps, approval_mode="ultra")
    rep = resume_task(cfg, deps, "ro-resume")
    assert rep.stop_reason == "finish"
    assert not (ws / "bad.txt").exists()
