from harness.actions import Action
from harness.safety import danger_reason
from harness.secret_tags import SecretMasker
from harness.tui.ansi_sanitize import sanitize_terminal_output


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
    from harness.sprint_mode import SprintConfig, SprintPacer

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

    from harness.loop import AgentLoop
    from harness.safety import SHELL_ACTION_TYPES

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
    from harness.preflight import detect

    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
    seen = detect(tmp_path)
    assert seen.commands["test"] == ("pytest -q",)
    assert seen.llm_steps == 0 and seen.within_budget and seen.elapsed_ms < 150
