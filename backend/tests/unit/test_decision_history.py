"""История решений: курсор, проекция проекта, CSV без формул, флаг."""

import uuid

from swarmdeck.services import decision_history as dh


def test_project_of():
    pid = uuid.uuid4()
    assert dh.project_of({"project_id": str(pid)}) == pid
    assert dh.project_of({"project_id": "bad"}) is None
    assert dh.project_of(None) is None


def test_csv_escapes_formulas():
    item = {"created_at": "t", "subject_kind": "task", "subject_id": "1", "action": "=cmd()", "actor_id": None,
            "project_id": None, "payload": {"a": "+1"}}
    out = dh.to_csv([item])
    assert "'=cmd()" in out and out.splitlines()[0].startswith("created_at")


def test_parse_cursor_none():
    assert dh.parse_cursor(None) is None
