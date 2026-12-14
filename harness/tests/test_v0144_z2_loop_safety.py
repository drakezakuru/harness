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
