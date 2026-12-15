from sqwidix.actions import Action
from sqwidix.safety import danger_reason
from sqwidix.secret_tags import SecretMasker
from sqwidix.tui.ansi_sanitize import sanitize_terminal_output


def test_file_mutations_outside_workspace_need_safety_gate(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for tool in ("write", "edit", "delete"):
        assert danger_reason(Action(tool, {"path": str(tmp_path / "other.txt")}), workspace)


def test_terminal_always_drops_direction_overrides():
    text = "\x1b[32mben\u202eign\u2069\x1b[0m"
    assert sanitize_terminal_output(text) == "benign"
    assert sanitize_terminal_output(text, allow_sgr=True) == "\x1b[32mbenign\x1b[0m"


def test_untrusted_tag_does_not_surface_secret():
    masker = SecretMasker()
    tag = masker.mask("example-only", destination="local", tool="read")
    assert masker.scrub_text("result: example-only") == f"result: {tag}"
    masker.wipe()
    assert masker.scrub_text("example-only") == "example-only"


def test_sprint_restore_counts_spent_time():
    from sqwidix.sprint_mode import SprintConfig, SprintPacer

    clock = [5.0]
    pacer = SprintPacer(SprintConfig(enabled=True, budget_seconds=20), clock=lambda: clock[0])
    clock[0] = 12.0
    pacer.record_step(2)
    checkpoint = pacer.to_dict()
    clock[0] = 100.0
    resumed = SprintPacer.from_dict(checkpoint, clock=lambda: clock[0])
    assert resumed.remaining_seconds() == 13
    assert resumed.steps == 2
    clock[0] = 113.0
    assert resumed.is_expired()


def test_denied_action_cannot_ask_for_confirmation():
    from types import SimpleNamespace
    from unittest.mock import Mock

    from sqwidix.loop import AgentLoop
    from sqwidix.safety import SHELL_ACTION_TYPES

    denied = Mock(is_denied=True, reason="policy denied")
    sentinel = object()
    tool = sorted(SHELL_ACTION_TYPES)[0]
    fake_loop = SimpleNamespace(
        s=SimpleNamespace(approval_policy=Mock(), hooks=None),
        allowed={tool}, _brief=lambda _: "",
        _destructive_refusal_guard=SimpleNamespace(evaluate=lambda _: denied),
        _done_step=Mock(return_value=sentinel),
    )
    assert AgentLoop._prepare_tool(fake_loop, Action(tool, {})) is sentinel
    fake_loop.s.approval_policy.confirmation_reason.assert_not_called()


def test_zero_step_preflight_does_not_run_commands(tmp_path):
    from sqwidix.preflight import detect

    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
    seen = detect(tmp_path)
    assert seen.commands["test"] == ("pytest -q",)
    assert seen.llm_steps == 0 and seen.within_budget and seen.elapsed_ms < 150


def test_opt_in_shadow_roundtrip_preserves_unselected_files(tmp_path):
    import hashlib

    from sqwidix.rewind import SessionRewind

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    owner_file = workspace / "owner.txt"
    owner_file.write_text("current")
    target = workspace / "draft.txt"
    target.write_text("before")
    session_dir = tmp_path / "session-z2"
    session_dir.mkdir()
    store = tmp_path / "shadow"
    rewind = SessionRewind(session_dir, workspace)
    snapshot = rewind.capture_shadow(store, paths=("draft.txt",))
    target.write_text("after")
    assert rewind.apply_shadow(store, snapshot, expected={"draft.txt": hashlib.sha256(b"after").hexdigest()}) == ("draft.txt",)
    assert target.read_text() == "before"
    assert owner_file.read_text() == "current"


def test_port_claim_can_block_mutating_git_only_while_live(tmp_path):
    import pytest

    from sqwidix.file_claims import FileClaimStore
    from sqwidix.port import ToolError
    from sqwidix.tools import LocalPort

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = FileClaimStore(tmp_path / "claims", pid_alive=lambda *_: True)
    port = LocalPort(workspace, file_claims=store, worker_id="one", tab_id="tab-one")
    contender = LocalPort(workspace, file_claims=store, worker_id="two", tab_id="tab-two")
    assert port.begin_claimed_write("draft.txt")
    assert contender.claim_warning("draft.txt")
    contender.guard_git(["status"])
    with pytest.raises(ToolError, match="active step"):
        contender.guard_git(["add", "--", "draft.txt"])
    port.end_claimed_write()
    contender.guard_git(["add", "--", "draft.txt"])
    assert not contender.claim_warning("draft.txt")


def test_hashline_actions_use_real_local_safety_and_write_journal(tmp_path):
    import json

    from sqwidix.config import Config, ModelConfig, SessionConfig, WorkspaceConfig
    from sqwidix.edit_blocks import line_anchor
    from sqwidix.limits import Limits
    from sqwidix.loop import Deps, run_task
    from sqwidix.model import ModelReply
    from sqwidix.write_journal import WriteJournal

    ws = tmp_path / "ws"
    ws.mkdir()
    src = ws / "draft.txt"
    src.write_text("before\n")
    anchor = line_anchor(1, "before")
    actions = iter([
        {"action": "read", "params": {"path": "draft.txt", "hashline": True}},
        {"action": "edit", "params": {"path": "draft.txt", "hashline_edits": [
            {"anchor": anchor, "replace": "after"},
        ]}},
        {"action": "finish", "params": {"summary": "updated", "limitations": ""}},
    ])

    class Model:
        def complete(self, messages):
            action = next(actions)
            if action["action"] == "edit":
                assert any(anchor in message["content"] for message in messages)
            return ModelReply(text=json.dumps(action), input_tokens=1, output_tokens=1)

    cfg = Config(model=ModelConfig(model="fake-local"), workspace=WorkspaceConfig(root=str(ws)),
                 session=SessionConfig(dir=str(tmp_path / "sessions")), limits=Limits(steps=10))
    result = run_task(cfg, Deps(model=Model(), approval_mode="ultra", unsafe_auto=True), "edit draft", "hashline")
    assert result.stop_reason == "finish"
    assert src.read_text() == "after\n"
    journal = WriteJournal(tmp_path / "sessions" / "hashline")
    assert [record.phase for record in journal.records] == ["before", "after"]

def test_local_options_are_rejected_before_generic_port_dispatch():
    from unittest.mock import Mock

    import pytest

    from sqwidix.actions import validate
    from sqwidix.port import ToolError, call

    port = Mock()
    with pytest.raises(ToolError, match="foreground loop"):
        call(port, validate("read", {"path": "draft.txt", "hashline": True}))
    port.read.assert_not_called()


def test_repeat_guard_warns_then_stops_identical_consecutive_reads(tmp_path):
    from pathlib import Path
    from conftest import FakeBridge, FakeModel, act, make_config, make_deps
    from sqwidix.loop import run_task

    cfg = make_config(tmp_path, limits={"no_progress_steps": 40})
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "draft.txt").write_text("same")
    model = FakeModel([act("read", path="draft.txt")] * 9)
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "read draft", "repeat")
    assert report.stop_reason == "repeat_guard" and 3 < report.steps < 9
    assert any("повтор остановит цикл" in m["content"] for call_messages in model.calls for m in call_messages)


def test_repeat_warning_does_not_survive_intervening_progress(tmp_path):
    from pathlib import Path
    from conftest import FakeBridge, FakeModel, act, make_config, make_deps
    from sqwidix.loop import run_task

    cfg = make_config(tmp_path, limits={"no_progress_steps": 40})
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True, exist_ok=True)
    for name in ("same", "progress"):
        (ws / f"{name}.txt").write_text(name)
    repeat = act("read", path="same.txt")
    # W045-07 (0.1.4.5): N-й повтор (N=3) — предупреждение, N+1-й — stop; поэтому серия до прогресса — 3.
    model = FakeModel([repeat] * 3 + [act("read", path="progress.txt")] + [repeat] * 3
                      + [act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "read two drafts", "intermittent")
    assert (report.stop_reason, report.steps) == ("finish", 8)
    assert any("повтор остановит цикл" in m["content"] for msgs in model.calls for m in msgs)
