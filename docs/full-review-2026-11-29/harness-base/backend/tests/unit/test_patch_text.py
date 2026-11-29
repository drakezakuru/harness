"""L8-PATCH: стратегии замены, уникальность, идемпотентность и V4A-защита пути.

Проверяются и чистое ядро, и настоящий путь `parse_action → _execute → ServicePort.patch`
с реальными файлами: CRLF, отсутствие завершающего перевода строки и отказ без записи.
"""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest

from swarmdeck.agents.actions import ActionError, Patch, parse_action
from swarmdeck.agents.journaling import JournalingPort
from swarmdeck.agents.loop import Observation, ToolRefused, _execute
from swarmdeck.agents.service_port import ServicePort
from swarmdeck.services import patch_text

RUN, TASK = uuid.UUID(int=211), uuid.UUID(int=212)


def make_port() -> ServicePort:
    async def chat(_messages):
        return "ответ"

    return ServicePort(
        None, task_id=TASK, run_id=RUN, run_token="tok", owner_id=uuid.UUID(int=213),
        capabilities=("files.read", "files.write"), chat_fn=chat, storage=None, producer_id=uuid.UUID(int=214),
    )


def hunk(old: str, new: str, **extra):
    return {"old": old, "new": new, **extra}


def test_exact_strategy_replaces_one_occurrence():
    result = patch_text.apply_patch("alpha = 1\nbeta = 1\n", [hunk("alpha = 1", "alpha = 2")])
    assert result.text == "alpha = 2\nbeta = 1\n"
    assert (result.applied, result.already_applied, result.match_counts) == (1, 0, (1,))


def test_ignore_indent_strategy_matches_and_keeps_target_indentation():
    source = "def f():\n        return 1\n"
    result = patch_text.apply_patch(source, [hunk("return 1", "return 2")], strategy="ignore_indent")
    assert result.text == "def f():\n        return 2\n"
    assert result.match_counts == (1,)


def test_normalized_ws_strategy_matches_tabs_repeated_spaces_and_line_breaks():
    source = "def f():\r\n\treturn   1\r\n"
    result = patch_text.apply_patch(
        source, [hunk("def f():\n    return 1", "def f():\n    return 2")], strategy="normalized_ws"
    )
    assert result.text == "def f():\r\n    return 2\r\n"
    assert result.match_counts == (1,)


def test_replace_all_replaces_every_occurrence_and_reports_count():
    result = patch_text.apply_patch("x\nx\nx\n", [hunk("x", "y")], replace_all=True)
    assert result.text == "y\ny\ny\n"
    assert (result.applied, result.match_counts) == (1, (3,))


def test_per_hunk_replace_all_overrides_the_global_flag():
    result = patch_text.apply_patch("x\nx\n", [hunk("x", "y", replace_all=True)])
    assert result.text == "y\ny\n" and result.match_counts == (2,)
    with pytest.raises(patch_text.PatchError) as refused:
        patch_text.apply_patch("x\nx\n", [hunk("x", "y", replace_all=False)], replace_all=True)
    assert refused.value.code == "ambiguous_match" and refused.value.count == 2


def test_ambiguous_match_counts_hits_without_mutating_the_file(tmp_path):
    target = tmp_path / "dup.txt"
    original = "needle\nneedle\n"
    target.write_bytes(original.encode())
    with pytest.raises(ToolRefused) as refused:
        asyncio.run(make_port().patch("dup.txt", [hunk("needle", "replaced")], root=str(tmp_path)))
    assert refused.value.code == "ambiguous_match"
    assert "совпадений 2" in str(refused.value)
    assert target.read_bytes() == original.encode()


def test_later_ambiguous_hunk_leaves_the_earlier_one_unwritten(tmp_path):
    target = tmp_path / "atomic.txt"
    original = "one\ndup\ndup\n"
    target.write_bytes(original.encode())
    hunks = [hunk("one", "first"), hunk("dup", "second")]
    with pytest.raises(ToolRefused) as refused:
        asyncio.run(make_port().patch("atomic.txt", hunks, root=str(tmp_path)))
    assert refused.value.code == "ambiguous_match"
    assert target.read_bytes() == original.encode()


def test_already_applied_patch_is_recognised_and_not_duplicated(tmp_path):
    target = tmp_path / "idem.txt"
    target.write_text("value = 1\n", encoding="utf-8")
    port = make_port()
    first = asyncio.run(port.patch("idem.txt", [hunk("value = 1", "value = 2")], root=str(tmp_path)))
    written = target.read_bytes()
    second = asyncio.run(port.patch("idem.txt", [hunk("value = 1", "value = 2")], root=str(tmp_path)))
    assert "замен 1" in first.text and "уже применено 0" in first.text
    assert "уже применено 1" in second.text and "замен 0" in second.text
    assert target.read_bytes() == written == b"value = 2\n"


def test_mixed_hunks_apply_the_new_and_skip_the_already_applied(tmp_path):
    target = tmp_path / "mixed.txt"
    target.write_text("a = 2\nb = 1\n", encoding="utf-8")
    obs = asyncio.run(make_port().patch("mixed.txt", [
        hunk("a = 1", "a = 2"), hunk("b = 1", "b = 2"),
    ], root=str(tmp_path)))
    assert "замен 1" in obs.text and "уже применено 1" in obs.text
    assert target.read_text(encoding="utf-8") == "a = 2\nb = 2\n"


@pytest.mark.parametrize("evil", ["../secret.txt", "sub/../../secret.txt", "..\\secret.txt", "sub/..\\secret.txt"])
def test_v4a_rejects_dotdot_traversal(tmp_path, evil):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("private", encoding="utf-8")
    with pytest.raises(ToolRefused) as refused:
        asyncio.run(make_port().patch(evil, [hunk("private", "stolen")], root=str(workspace)))
    assert refused.value.code == "path_traversal"
    assert secret.read_text(encoding="utf-8") == "private"


def test_v4a_rejects_absolute_path_outside_workspace_and_symlink_escape(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("private", encoding="utf-8")
    (workspace / "link.txt").symlink_to(outside)
    port = make_port()
    with pytest.raises(ToolRefused) as refused:
        asyncio.run(port.patch(str(outside), [hunk("private", "stolen")], root=str(workspace)))
    assert refused.value.code == "path_outside_workspace"
    with pytest.raises(ToolRefused) as refused:
        asyncio.run(port.patch("link.txt", [hunk("private", "stolen")], root=str(workspace)))
    assert refused.value.code == "path_outside_workspace"
    assert outside.read_text(encoding="utf-8") == "private"


def test_v4a_allows_an_absolute_path_inside_the_workspace(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "inside.txt"
    target.write_text("private", encoding="utf-8")
    obs = asyncio.run(make_port().patch(str(target), [hunk("private", "public")], root=str(workspace)))
    assert "замен 1" in obs.text and target.read_text(encoding="utf-8") == "public"


def test_crlf_line_endings_survive_a_normalized_whitespace_patch(tmp_path):
    target = tmp_path / "windows.txt"
    original = b"first = 1\r\nsecond = 1\r\nthird = 1\r\n"
    target.write_bytes(original)
    result = patch_text.apply_patch(
        original.decode(), [hunk("first = 1\nsecond = 1", "first = 2\nsecond = 2")], strategy="normalized_ws"
    )
    target.write_bytes(result.text.encode())
    raw = target.read_bytes()
    assert raw == b"first = 2\r\nsecond = 2\r\nthird = 1\r\n"
    assert raw.count(b"\r\n") == 3 and raw.count(b"\n") == 3
    summary = patch_text.PatchResult(
        result.text, 1, 0, (1,), ("normalized_ws",), (False,)
    ).summary("windows.txt")
    assert "strategy=normalized_ws" in summary


def test_file_without_trailing_newline_is_not_given_one(tmp_path):
    target = tmp_path / "tail.txt"
    target.write_bytes(b"x = 1")
    asyncio.run(make_port().patch("tail.txt", [hunk("x = 1", "x = 2")], root=str(tmp_path)))
    assert target.read_bytes() == b"x = 2"


def test_deletion_at_end_of_file_keeps_the_missing_final_newline():
    result = patch_text.apply_patch("keep\nDROP", [hunk("\nDROP", "")])
    assert result.text == "keep"


def test_parse_action_accepts_strategies_and_replace_all():
    parsed = parse_action(json.dumps({
        "action": "patch", "path": "a.py", "strategy": "ignore_indent", "replace_all": True,
        "hunks": [
            {"old": "a", "new": "b"},
            {"old": "c", "new": "d", "strategy": "exact", "replace_all": False},
        ],
    }))
    assert isinstance(parsed, Patch)
    assert (parsed.strategy, parsed.replace_all) == ("ignore_indent", True)
    assert parsed.hunks[0]["strategy"] == "ignore_indent" and parsed.hunks[0]["replace_all"] is True
    assert parsed.hunks[1]["strategy"] == "exact" and parsed.hunks[1]["replace_all"] is False
    with pytest.raises(ActionError):
        parse_action(json.dumps({"action": "patch", "path": "a.py", "strategy": "magic", "hunks": []}))
    with pytest.raises(ActionError):
        parse_action(json.dumps({"action": "patch", "path": "a.py", "replace_all": "yes", "hunks": []}))


def test_loop_folds_global_strategy_into_each_hunk():
    seen = []

    class RecordingPort:
        async def patch(self, path, hunks, *, root):
            seen.append((path, hunks, root))
            return Observation("ok")

        async def heartbeat(self):
            return None

    action = parse_action(json.dumps({
        "action": "patch", "path": "a.py", "strategy": "normalized_ws", "replace_all": True,
        "hunks": [{"old": "a", "new": "b"}],
    }))
    state = type("_S", (), {"messages": [], "workspace": "/ws", "search_counts": {}, "screen": None})()
    assert asyncio.run(_execute(action, state, RecordingPort())) is None
    assert seen[0][0] == "a.py" and seen[0][2] == "/ws"
    assert seen[0][1][0]["strategy"] == "normalized_ws" and seen[0][1][0]["replace_all"] is True


def test_empty_old_is_rejected():
    with pytest.raises(patch_text.PatchError) as refused:
        patch_text.apply_patch("text", [hunk("", "x")])
    assert refused.value.code == "empty_old"


def test_find_spans_uses_non_overlapping_positions():
    assert patch_text.find_spans("aaaa", "aa") == [(0, 2), (2, 4)]


def test_port_reads_and_writes_raw_bytes_without_newline_translation(tmp_path):
    target = tmp_path / "raw.txt"
    target.write_bytes(b"a = 1\r\nb = 1")
    asyncio.run(make_port().patch("raw.txt", [hunk("b = 1", "b = 2")], root=str(tmp_path)))
    assert target.read_bytes() == b"a = 1\r\nb = 2"


def test_journaling_wrapper_forwards_patch_the_production_path(tmp_path):
    target = tmp_path / "wrapped.txt"
    target.write_text("x = 1\n", encoding="utf-8")
    wrapper = JournalingPort(make_port(), None, task_id=TASK, run_id=RUN)

    async def no_journal(*_args, **_kwargs):
        return None

    wrapper._write = no_journal
    wrapper._event = no_journal
    obs = asyncio.run(wrapper.patch("wrapped.txt", [hunk("x = 1", "x = 2")], root=str(tmp_path)))
    assert "замен 1" in obs.text
    assert target.read_text(encoding="utf-8") == "x = 2\n"


def test_strategy_aliases_are_normalised():
    assert patch_text.normalize_strategy("ignore-indent") == "ignore_indent"
    assert patch_text.normalize_strategy("normalize_whitespace") == "normalized_ws"
    result = patch_text.apply_patch(
        "def f():\n        return 1\n", [hunk("return 1", "return 2", strategy="ignore-indent")]
    )
    assert result.text == "def f():\n        return 2\n"


def test_module_exports_the_expected_strategies():
    assert patch_text.MATCH_STRATEGIES == ("exact", "ignore_indent", "normalized_ws")
    assert patch_text.DEFAULT_STRATEGY == "exact"
