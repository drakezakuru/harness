from __future__ import annotations

from pathlib import Path

import pytest

from sqwidix.compaction import compact_messages
from sqwidix.patch import TurnCheckpointStore, apply_search_replace, apply_unified_diff
from sqwidix.port import ToolError
from sqwidix.ui_cards import CardAction, InteractiveCard


def test_search_replace_and_unified_diff_and_turn_undo(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("def greet():\n    return 'hello'\n", encoding="utf-8")

    store = TurnCheckpointStore(tmp_path / ".state", tmp_path)
    cp1 = store.save(1, ["app.py"])

    res = apply_search_replace(tmp_path, "app.py", "return 'hello'", "return 'world'")
    assert res["replacements"] == 1
    assert "world" in target.read_text(encoding="utf-8")

    diff = (
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def greet():\n"
        "-    return 'world'\n"
        "+    return 'harness'\n"
    )
    modified = apply_unified_diff(tmp_path, diff)
    assert modified == ["app.py"]
    assert "harness" in target.read_text(encoding="utf-8")

    # Откат к cp1 возвращает исходный текст
    restored = store.undo(cp1.checkpoint_id)
    assert restored == ["app.py"]
    assert "hello" in target.read_text(encoding="utf-8")

    # Защита от path traversal и секретов
    with pytest.raises(ToolError):
        apply_search_replace(tmp_path, "../outside.txt", "a", "b")
    with pytest.raises(ToolError):
        apply_search_replace(tmp_path, ".env", "a", "b")


def test_compaction_preserves_stable_system_prefix_and_recent_turns() -> None:
    msgs = [{"role": "system", "content": "STABLE_SYSTEM_PREFIX"}]
    for i in range(12):
        msgs.append({"role": "user", "content": f"Turn {i}: " + ("x" * 200)})
        msgs.append({"role": "assistant", "content": f"Reply {i}: " + ("y" * 200)})

    res = compact_messages(msgs, max_chars=2000, keep_recent=4)
    assert res.compacted is True
    assert res.messages[0] == msgs[0]
    assert res.messages[1]["content"].startswith("[Сжатая история:")
    assert res.messages[-4:] == msgs[-4:]
    assert res.chars_after < res.chars_before


def test_interactive_card_renders_escaped_html_and_actions() -> None:
    card = InteractiveCard(
        title="Build <Passed>",
        summary="33 tests ok",
        metrics={"Tests": 33, "Errors": 0},
        actions=(CardAction(id="next", label="Next step", action_type="prompt", payload="run deploy"),),
    )
    data = card.to_dict()
    assert data["kind"] == "interactive_card"
    assert "&lt;Passed&gt;" in data["html"]
    assert 'data-action-id="next"' in data["html"]
