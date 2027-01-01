"""A09: local archive preserves a fork, never revives old decisions."""

import io
import json
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix.cli import main
from sqwidix.handoff import HandoffStore
from sqwidix.loop import resume_task, run_task
from sqwidix.model import ModelError
from sqwidix.questions import QuestionError, QuestionStore
from sqwidix.session import Session, SessionError, fork_session_at_turn


def _cli(cfg, config, command, sid):
    config.write_text(
        f"[workspace]\nroot = {json.dumps(cfg.workspace.root)}\n"
        f"[session]\ndir = {json.dumps(cfg.session.dir)}\n"
    )
    out, err = io.StringIO(), io.StringIO()
    args = ["sessions", command] + ([sid] if sid else [])
    code = main([*args, "--config", str(config), "--offline", "--json"], stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def test_fork_archive_parent_and_reconfirm_old_decision(tmp_path):
    cfg = make_config(tmp_path)
    asked = []
    model = FakeModel([
        act("write", path="note.txt", content="parent"),
        act("ask_user", text="Продолжить?", background=True), ModelError("pause"),
    ])
    deps, _ = make_deps(model, FakeBridge(), approval_mode="careful", confirm=lambda *args: asked.append(args) or "session")
    assert run_task(cfg, deps, "сохранить историю", "parent").partial
    parent = Session(Path(cfg.session.dir), "parent")
    queue = QuestionStore(parent.dir)
    old = queue.head()
    assert old is not None and len(asked) == 1
    child_id = fork_session_at_turn(parent.dir, 0)
    child = Session(Path(cfg.session.dir), child_id)
    original = {name: (parent.dir / name).read_bytes() for name in ("checkpoint.json", "session.jsonl", "questions.jsonl")}
    config = tmp_path / "config.toml"
    code, out, err = _cli(cfg, config, "archive", parent.id)
    assert code == 0, err
    assert json.loads(out)["archived"] is True
    assert _cli(cfg, config, "archive", parent.id) == (code, out, err)
    assert (parent.dir / "lifecycle.json").stat().st_mode & 0o777 == 0o600
    for source in (queue, QuestionStore(parent.dir)):
        with pytest.raises(QuestionError, match="archiv|stale|pending"):
            source.answer(old.question_id, text="старое подтверждение")
    unused = FakeModel([act("finish", summary="must not run")])
    with pytest.raises(SessionError, match="архив"):
        resume_task(cfg, make_deps(unused, FakeBridge())[0], parent.id)
    assert unused.calls == []
    listing = _cli(cfg, config, "list", "")[1]
    items = {item["session_id"]: item for item in json.loads(listing)["items"]}
    assert items[parent.id]["archived"] is True and items[child_id]["archived"] is False
    branch_prompts = []
    fresh = FakeModel([act("write", path="note.txt", content="child"), ModelError("pause child")])
    next_deps, _ = make_deps(fresh, FakeBridge(), approval_mode="careful",
                           confirm=lambda *args: branch_prompts.append(args) or "session")
    assert resume_task(cfg, next_deps, child_id).stop_reason == "model_error"
    assert len(branch_prompts) == 1, "a parent session grant is not a grant to its fork"
    ask = FakeModel([act("ask_user", text="Продолжить?")])
    ask_deps, _ = make_deps(ask, FakeBridge(), non_interactive=True)
    assert resume_task(cfg, ask_deps, child_id).stop_reason == "input_required"
    child_queue = QuestionStore(child.dir)
    current = child_queue.head()
    assert current and current.question_id != old.question_id
    with pytest.raises(QuestionError):
        child_queue.answer(old.question_id, text="не тот вопрос")
    child_queue.answer(current.question_id, text="новое подтверждение")
    again = FakeModel([act("finish", summary="готово")])
    assert resume_task(cfg, make_deps(again, FakeBridge())[0], child_id).stop_reason == "finish"
    assert any("новое подтверждение" in m["content"] for m in again.calls[0])
    assert child.read_checkpoint()["goal"] == "сохранить историю"
    assert child.read_tool_intents()[-1]["status"] == "completed"
    assert {name: (parent.dir / name).read_bytes() for name in original} == original
    assert _cli(cfg, config, "show", parent.id)[0] == 0
    assert _cli(cfg, config, "unarchive", parent.id)[0] == 0
    assert _cli(cfg, config, "unarchive", parent.id)[0] == 0
    with pytest.raises(QuestionError, match="stale|pending"):
        QuestionStore(parent.dir).answer(old.question_id, text="старое подтверждение")
    restarted = QuestionStore(parent.dir)
    question = restarted.ask(text="Подтвердить заново?", step=10)
    assert question.question_id != old.question_id
    restarted.answer(question.question_id, text="свежее решение")
    assert (Path(cfg.workspace.root) / "note.txt").read_text() == "child"


def test_unarchive_requires_fresh_session_grant(tmp_path):
    cfg = make_config(tmp_path)
    first = FakeModel([act("write", path="note.txt", content="before"), ModelError("pause")])
    deps, _ = make_deps(first, FakeBridge(), approval_mode="careful", confirm=lambda *_: "session")
    assert run_task(cfg, deps, "verify", "grant").partial
    config = tmp_path / "config.toml"
    assert _cli(cfg, config, "archive", "grant")[0] == 0
    assert _cli(cfg, config, "unarchive", "grant")[0] == 0
    asked = []
    again = FakeModel([act("write", path="note.txt", content="after"), act("finish", summary="done")])
    resumed, _ = make_deps(again, FakeBridge(), approval_mode="careful",
                          confirm=lambda *args: asked.append(args) or "session")
    assert resume_task(cfg, resumed, "grant").stop_reason == "finish"
    assert len(asked) == 1


@pytest.mark.parametrize("answered", [False, True])
def test_unarchive_reissues_blocking_question_and_ignores_old_answer(tmp_path, answered):
    cfg = make_config(tmp_path)
    first = FakeModel([act("ask_user", text="Точно продолжить?")])
    deps, _ = make_deps(first, FakeBridge(), non_interactive=True)
    assert run_task(cfg, deps, "verify", "question").stop_reason == "input_required"
    session = Session(Path(cfg.session.dir), "question")
    old = QuestionStore(session.dir).head()
    if answered:
        QuestionStore(session.dir).answer(old.question_id, text="obsolete answer")
    config = tmp_path / "config.toml"
    assert _cli(cfg, config, "archive", session.id)[0] == 0
    assert _cli(cfg, config, "unarchive", session.id)[0] == 0
    model = FakeModel([act("finish", summary="done")])
    next_deps, _ = make_deps(model, FakeBridge(), non_interactive=True)
    assert resume_task(cfg, next_deps, session.id).stop_reason == "input_required"
    assert model.calls == []
    fresh = QuestionStore(session.dir).head()
    assert fresh and fresh.question_id != old.question_id and fresh.text == old.text
    assert resume_task(cfg, next_deps, session.id).stop_reason == "input_required"
    assert QuestionStore(session.dir).head().question_id == fresh.question_id
    QuestionStore(session.dir).answer(fresh.question_id, text="fresh answer")
    assert resume_task(cfg, next_deps, session.id).stop_reason == "finish"
    assert "fresh answer" in json.dumps(model.calls) and "obsolete answer" not in json.dumps(model.calls)


def test_unarchive_excludes_old_background_answer(tmp_path):
    cfg = make_config(tmp_path)
    first = FakeModel([act("ask_user", text="Старый фон?", background=True), ModelError("pause")])
    assert run_task(cfg, make_deps(first, FakeBridge())[0], "verify", "background").partial
    session = Session(Path(cfg.session.dir), "background")
    store = QuestionStore(session.dir)
    store.answer(store.head().question_id, text="obsolete answer")
    config = tmp_path / "config.toml"
    assert _cli(cfg, config, "archive", session.id)[0] == 0
    assert _cli(cfg, config, "unarchive", session.id)[0] == 0
    assert store.answered_background() == []
    assert QuestionStore(session.dir).answered_background() == []
    model = FakeModel([act("finish", summary="done")])
    assert resume_task(cfg, make_deps(model, FakeBridge())[0], session.id).stop_reason == "finish"
    assert "obsolete answer" not in json.dumps(model.calls)


def test_archive_refuses_busy_or_symlinked_session(tmp_path):
    cfg = make_config(tmp_path)
    session = Session(Path(cfg.session.dir), "busy").create()
    config = tmp_path / "config.toml"
    with HandoffStore(session.dir).claim():
        assert _cli(cfg, config, "archive", session.id)[0] != 0
        assert not (session.dir / "lifecycle.json").exists()
    other = tmp_path / "outside"
    other.mkdir()
    (session.dir.parent / "link").symlink_to(other, target_is_directory=True)
    assert _cli(cfg, config, "archive", "link")[0] != 0
    assert list(other.iterdir()) == []


@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_archive_rejects_linked_run_lock_before_writing(tmp_path, link):
    import os

    cfg = make_config(tmp_path)
    session = Session(Path(cfg.session.dir), "unsafe-lock").create()
    outside = tmp_path / "owner.txt"
    outside.write_text("preserve owner bytes")
    lock = session.dir / ".handoff-run.lock"
    if link == "symlink":
        lock.symlink_to(outside)
    else:
        os.link(outside, lock)
    assert _cli(cfg, tmp_path / "config.toml", "archive", session.id)[0] != 0
    assert outside.read_text() == "preserve owner bytes"
    assert not (session.dir / "lifecycle.json").exists()


def test_last_skips_archive_and_human_listing_marks_it(tmp_path):
    from sqwidix.cli import _newest_local

    cfg = make_config(tmp_path)
    for sid in ("a-active", "z-archive"):
        Session(Path(cfg.session.dir), sid).create().append_step({"kind": "start", "task": sid})
    config = tmp_path / "config.toml"
    assert _cli(cfg, config, "archive", "z-archive")[0] == 0
    assert _newest_local(Path(cfg.session.dir)) == "a-active"
    out, err = io.StringIO(), io.StringIO()
    assert main(["sessions", "list", "--config", str(config), "--offline"], stdout=out, stderr=err) == 0
    assert "z-archive  [архив]" in out.getvalue()


@pytest.mark.parametrize("kind", ["invalid", "version", "symlink"])
def test_archive_state_fails_closed_without_model_or_external_write(tmp_path, kind):
    cfg = make_config(tmp_path)
    session = Session(Path(cfg.session.dir), "bad-state").create()
    config = tmp_path / "config.toml"
    lifecycle = session.dir / "lifecycle.json"
    outside = tmp_path / "outside.json"
    outside.write_text('{"preserve":true}')
    if kind == "symlink":
        lifecycle.symlink_to(outside)
    else:
        lifecycle.write_text("{" if kind == "invalid" else json.dumps({"version": 99, "archived": False}))
    before = lifecycle.read_bytes()
    assert _cli(cfg, config, "archive", session.id)[0] != 0
    model = FakeModel([act("finish", summary="not called")])
    with pytest.raises(SessionError):
        resume_task(cfg, make_deps(model, FakeBridge())[0], session.id)
    assert model.calls == [] and lifecycle.read_bytes() == before
    assert outside.read_text() == '{"preserve":true}'


def test_archive_disk_failure_keeps_original_state(tmp_path, monkeypatch):
    from sqwidix import session as session_module

    cfg = make_config(tmp_path)
    session = Session(Path(cfg.session.dir), "disk").create()
    config = tmp_path / "config.toml"
    original = session_module.atomic_write_bytes

    def fail(path, *args, **kwargs):
        if Path(path).name == "lifecycle.json":
            raise OSError("synthetic archive write refusal")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(session_module, "atomic_write_bytes", fail)
    assert _cli(cfg, config, "archive", session.id)[0] != 0
    assert not (session.dir / "lifecycle.json").exists()
