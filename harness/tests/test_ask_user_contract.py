from __future__ import annotations

from pathlib import Path

import pytest

from harness.questions import QuestionError, QuestionStore
from harness.subagent_registry import default_registry


def test_ask_user_root_only_contract_and_idempotent_answer(tmp_path: Path) -> None:
    reg = default_registry()
    assert reg.get("reviewer").can_ask_user is False
    assert reg.get("implementer").can_ask_user is False

    store = QuestionStore(tmp_path / "sess")
    with pytest.raises(PermissionError, match="root-only"):
        store.ask(text="Subagent prompt", step=1, depth=1, source="root.1")

    q = store.ask(
        text="Pick target format",
        step=2,
        options=[{"id": "json", "label": "JSON"}, {"id": "yaml", "label": "YAML"}],
        default="json",
        why="Ambiguous output format",
    )
    assert q.source == "root" and q.status == "pending"

    with pytest.raises(QuestionError):
        store.answer(q.question_id, option_id="json", text="also text")
    with pytest.raises(QuestionError):
        store.answer(q.question_id, option_id="invalid_opt")

    ans = store.answer(q.question_id, option_id="json")
    assert ans.status == "answered" and ans.answer_option_id == "json"
    # Idempotent replay succeeds
    assert store.answer(q.question_id, option_id="json").answer_option_id == "json"
    # Conflicting replay fails
    with pytest.raises(QuestionError):
        store.answer(q.question_id, option_id="yaml")
