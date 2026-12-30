"""S132-12 / S135-08 / S135-09: session rewind points, three restore modes and append-only forks."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import FakeModel, act, make_config, make_deps
from sqwidix.cli import main
from sqwidix.config import Config, CycleConfig, SessionConfig, WorkspaceConfig
from sqwidix.loop import Deps, resume_task, run_task
from sqwidix.port import ToolError
from sqwidix.rewind import SessionRewind, edit_and_resend
from sqwidix.session import (
    BOOKMARKS_FILE,
    CHECKPOINT_HISTORY,
    Session,
    SessionError,
    list_bookmarks,
    list_user_turns,
    read_rewind_history,
    resolve_bookmark,
    save_bookmark,
)
from sqwidix.snapshot import DEAD_END_NOTES_FILE, read_dead_end_notes, record_dead_end_note
from sqwidix.tui import LocalOfflineSwarmdeckClient, chat_repl
from sqwidix.tui.chat_repl import ChatReplState, _handle_slash
from sqwidix.write_journal import WriteHook, WriteJournal

SID = "20260101-000000-abcdef"


def _seed(tmp_path: Path) -> tuple[Path, Path, str]:
    """A finished session with three journaled writes: a=v1, b=b1, a=v2."""
    ws = tmp_path / "work"
    ws.mkdir()
    base = tmp_path / "sessions"
    session = Session(base, SID).create()
    session.append_step({"agent": "root", "step": 0, "kind": "start", "goal": "seed"})
    messages = [{"role": "system", "content": "system"}, {"role": "user", "content": "goal"}]

    def checkpoint(phase: str, seq: int) -> None:
        session.write_checkpoint({"role": "root", "goal": "seed", "step": seq, "protocol_errors": 0,
                                  "messages": list(messages), "write_seq": seq,
                                  "last_checkpoint_reason": "write" if phase == "after_write" else phase})

    hook = WriteHook(WriteJournal(base / SID), ws, checkpoint_cb=checkpoint)
    hook.execute_write("a.txt", b"v1\n", step=1)
    messages = [*messages, {"role": "assistant", "content": "write a v1"}]
    hook.execute_write("b.txt", b"b1\n", step=2)
    messages = [*messages, {"role": "assistant", "content": "write b"}]
    hook.execute_write("a.txt", b"v2\n", step=3)
    return ws, base, SID


def _lines(path: Path) -> list[str]:
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_loop_captures_a_rewind_point_for_every_mutating_write(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    model = FakeModel([
        act("write", path="one.txt", content="1\n"),
        act("write", path="two.txt", content="2\n"),
        act("finish", summary="done"),
    ])
    deps, _ = make_deps(model)
    report = run_task(cfg, deps, "two writes", "s-live")
    assert report.stop_reason == "finish"
    rows = read_rewind_history(Path(cfg.session.dir) / "s-live")
    assert [row["write_seq"] for row in rows] == [1, 2]
    points = SessionRewind(Path(cfg.session.dir) / "s-live", Path(cfg.workspace.root)).points()
    assert [point["write_seq"] for point in points] == [0, 1, 2]
    assert all(point["conversation"] for point in points)


def test_checkpoint_history_is_append_only_per_write(tmp_path: Path) -> None:
    ws, base, sid = _seed(tmp_path)
    history = read_rewind_history(base / sid)
    assert [row["write_seq"] for row in history] == [1, 2, 3]
    assert [len(row["checkpoint"]["messages"]) for row in history] == [2, 3, 4]
    assert all(row["kind"] == "rewind_point" for row in history)
    # Exactly one row per write: before_write is kept, the twin `write` checkpoint is not duplicated.
    assert len(_lines(base / sid / CHECKPOINT_HISTORY)) == 3
    assert ((base / sid / CHECKPOINT_HISTORY).stat().st_mode & 0o777) == 0o600


def test_points_list_files_and_conversation(tmp_path: Path) -> None:
    ws, base, sid = _seed(tmp_path)
    rewind = SessionRewind(base / sid, ws)
    points = rewind.points()
    assert [point["write_seq"] for point in points] == [0, 1, 2, 3]
    assert [point["path"] for point in points] == [None, "a.txt", "b.txt", "a.txt"]
    assert [point["conversation_messages"] for point in points] == [2, 2, 3, 4]
    assert all(point["files_available"] and point["conversation"] for point in points)
    assert points[0]["tracked_files"] == 2


def test_rewind_files_and_repeat_is_idempotent(tmp_path: Path) -> None:
    ws, base, sid = _seed(tmp_path)
    rewind = SessionRewind(base / sid, ws)
    journal = base / sid / "session.jsonl"
    before = len(_lines(journal))

    result = rewind.restore(1, "files")
    assert (ws / "a.txt").read_text(encoding="utf-8") == "v1\n"
    assert not (ws / "b.txt").exists()
    assert result.restored == ("a.txt",) and result.deleted == ("b.txt",)
    assert result.fork is None
    assert len(_lines(journal)) == before + 1
    event = json.loads(_lines(journal)[-1])
    assert event["kind"] == "restore" and event["rewind"] is True
    assert event["mode"] == "files" and event["to_write_seq"] == 1

    again = rewind.restore(1, "files")
    assert again.restored == () and again.deleted == ()
    assert (ws / "a.txt").read_text(encoding="utf-8") == "v1\n"
    assert len(_lines(journal)) == before + 2  # append-only: the first restore event is still there
    assert json.loads(_lines(journal)[-1])["kind"] == "restore"


def test_rewind_files_refuses_external_edit(tmp_path: Path) -> None:
    ws, base, sid = _seed(tmp_path)
    rewind = SessionRewind(base / sid, ws)
    (ws / "a.txt").write_text("user edit\n", encoding="utf-8")

    result = rewind.restore(1, "files")
    assert result.conflicts == ("a.txt",)
    assert (ws / "a.txt").read_text(encoding="utf-8") == "user edit\n"
    assert not (ws / "b.txt").exists()  # safe file still rewound
    event = json.loads(_lines(base / sid / "session.jsonl")[-1])
    assert event["conflicts"] == ["a.txt"]


def test_task_only_forks_conversation_and_keeps_files_and_history(tmp_path: Path) -> None:
    ws, base, sid = _seed(tmp_path)
    rewind = SessionRewind(base / sid, ws)
    checkpoint_before = (base / sid / "checkpoint.json").read_bytes()
    journal_before = len(_lines(base / sid / "session.jsonl"))

    first = rewind.restore(2, "task")
    assert first.fork is not None
    assert (ws / "a.txt").read_text(encoding="utf-8") == "v2\n"
    assert (ws / "b.txt").read_text(encoding="utf-8") == "b1\n"
    assert (base / sid / "checkpoint.json").read_bytes() == checkpoint_before  # original untouched
    assert len(_lines(base / sid / "session.jsonl")) == journal_before + 1

    fork = base / first.fork
    fork_checkpoint = json.loads((fork / "checkpoint.json").read_text(encoding="utf-8"))
    assert len(fork_checkpoint["messages"]) == 3
    assert fork_checkpoint["rewound_from"] == sid and fork_checkpoint["restore_mode"] == "task"
    fork_lines = _lines(fork / "session.jsonl")
    assert fork_lines[0] == _lines(base / sid / "session.jsonl")[0]  # history before the point is kept
    assert json.loads(fork_lines[-1])["kind"] == "restore"
    assert json.loads(fork_lines[-1])["fork"] is True

    second = rewind.restore(2, "task")
    assert second.fork != first.fork
    assert (base / first.fork).is_dir() and (base / second.fork).is_dir()
    assert len(_lines(base / sid / "session.jsonl")) == journal_before + 2


def test_both_restores_files_and_forks(tmp_path: Path) -> None:
    ws, base, sid = _seed(tmp_path)
    rewind = SessionRewind(base / sid, ws)
    result = rewind.restore(2, "both")
    assert (ws / "a.txt").read_text(encoding="utf-8") == "v1\n"
    assert (ws / "b.txt").read_text(encoding="utf-8") == "b1\n"
    assert result.fork is not None
    assert result.restored == ("a.txt",)
    assert result.kept == ("b.txt",)  # b.txt is already at its state after write 2 (b1)
    assert json.loads((base / result.fork / "checkpoint.json").read_text(encoding="utf-8"))["restore_mode"] == "both"


def test_initial_point_has_conversation_and_empty_files(tmp_path: Path) -> None:
    ws, base, sid = _seed(tmp_path)
    rewind = SessionRewind(base / sid, ws)
    result = rewind.restore(0, "both", dry_run=True)
    assert result.dry_run and result.conversation_messages == 2
    assert {item["status"] for item in result.plan} == {"safe"}
    applied = rewind.restore(0, "both")
    assert applied.deleted == ("a.txt", "b.txt")
    assert applied.fork is not None


def _config(tmp_path: Path) -> str:
    cfg = tmp_path / "local.toml"
    cfg.write_text(f'[workspace]\nroot = "{tmp_path / "work"}"\n[session]\ndir = "{tmp_path / "sessions"}"\n',
                   encoding="utf-8")
    return str(cfg)


def _advanced_chat_config(tmp_path: Path, base: Path) -> str:
    cfg = tmp_path / "chat-local.toml"
    cfg.write_text(
        f'[workspace]\nroot = "{tmp_path / "work"}"\n'
        f'[session]\ndir = "{base}"\n[cycle]\nprofile = "advanced"\n',
        encoding="utf-8",
    )
    return str(cfg)


def _seed_outside(tmp_path: Path) -> tuple[Path, Path, str]:
    """A session sibling outside configured `sessions/` with its own rewind journal."""
    ws = tmp_path / "work"
    ws.mkdir(mode=0o700)
    base = tmp_path / "sessions"
    base.mkdir(mode=0o700)
    outside_root = tmp_path
    outside_sid = "outside01"
    session = Session(outside_root, outside_sid).create()
    session.append_step({"agent": "root", "step": 0, "kind": "start", "goal": "outside"})
    messages = [{"role": "system", "content": "system"}, {"role": "user", "content": "outside goal"}]

    def checkpoint(phase: str, seq: int) -> None:
        session.write_checkpoint({"role": "root", "goal": "outside", "step": seq, "protocol_errors": 0,
                                  "messages": list(messages), "write_seq": seq,
                                  "last_checkpoint_reason": "write" if phase == "after_write" else phase})

    hook = WriteHook(WriteJournal(outside_root / outside_sid), ws, checkpoint_cb=checkpoint)
    hook.execute_write("a.txt", b"v1\n", step=1)
    hook.execute_write("a.txt", b"v2\n", step=2)
    return ws, outside_root, outside_sid


def test_cli_rewind_list_dry_run_and_apply(tmp_path: Path, capsys) -> None:
    ws, base, sid = _seed(tmp_path)
    cfg = _config(tmp_path)

    assert main(["sessions", "rewind", sid, "--list", "--config", cfg, "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["type"] == "sessions.rewind.list"
    assert [point["write_seq"] for point in listed["points"]] == [0, 1, 2, 3]

    assert main(["sessions", "rewind", "--last", "--list", "--config", cfg]) == 0
    assert "seq=3" in capsys.readouterr().out

    assert main(["sessions", "rewind", sid, "--to", "1", "--files", "--dry-run", "--config", cfg]) == 0
    assert "dry-run" in capsys.readouterr().out
    assert (ws / "a.txt").read_text(encoding="utf-8") == "v2\n"
    assert (ws / "b.txt").exists()

    # Without --yes and without a TTY the CLI refuses instead of silently mutating files.
    assert main(["sessions", "rewind", sid, "--to", "1", "--files", "--config", cfg]) == 2
    assert (ws / "a.txt").read_text(encoding="utf-8") == "v2\n"

    assert main(["sessions", "rewind", sid, "--to", "1", "--files", "--config", cfg, "--json"],
                input_fn=lambda _prompt: "y") == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["type"] == "sessions.rewind"
    assert applied["restored"] == ["a.txt"] and applied["deleted"] == ["b.txt"]
    assert (ws / "a.txt").read_text(encoding="utf-8") == "v1\n"
    assert not (ws / "b.txt").exists()

    # Repeating the same point is idempotent and still appends an event; --yes covers the script path.
    assert main(["sessions", "rewind", sid, "--to", "1", "--files", "--yes", "--config", cfg]) == 0
    assert (ws / "a.txt").read_text(encoding="utf-8") == "v1\n"

    assert main(["sessions", "rewind", sid, "--to", "2", "--task", "--yes", "--config", cfg]) == 0
    assert "fork разговора" in capsys.readouterr().out

    assert main(["sessions", "rewind", sid, "--to", "99", "--files", "--yes", "--config", cfg]) == 2

    # S135-09 names the same operation `restore`; both spellings share the implementation.
    assert main(["sessions", "restore", sid, "--to", "3", "--both", "--dry-run", "--config", cfg]) == 0
    assert "dry-run" in capsys.readouterr().out


def test_chat_rewind_lists_and_applies(tmp_path: Path) -> None:
    ws, base, sid = _seed(tmp_path)
    cfg = Config(workspace=WorkspaceConfig(root=str(ws)), session=SessionConfig(dir=str(base)),
                 cycle=CycleConfig(profile="advanced"))
    state = ChatReplState(cfg=cfg, deps=Deps(model=None), client=LocalOfflineSwarmdeckClient(cfg),
                          active_session_id=sid)  # type: ignore[arg-type]
    out: list[str] = []
    _handle_slash(state, "/rewind list", out.append)
    assert any("seq=3" in line for line in out)

    answers = iter(["2", "3", "y"])  # newest-first list index 2 -> seq=1, then files only
    _handle_slash(state, "/rewind", out.append, lambda _prompt: next(answers))
    assert (ws / "a.txt").read_text(encoding="utf-8") == "v1\n"
    assert any("событие restore" in line for line in out)

    answers = iter(["y"])
    _handle_slash(state, "/rewind 2 conversation", out.append, lambda _prompt: next(answers))
    assert any("fork" in line for line in out)


@pytest.mark.parametrize("sid_kind", ["relative", "absolute"])
def test_local_chat_session_rejects_escape_without_external_rewind(tmp_path: Path, sid_kind: str) -> None:
    ws, outside_root, outside_sid = _seed_outside(tmp_path)
    base = tmp_path / "sessions"
    cfg = _advanced_chat_config(tmp_path, base)
    sid = f"../{outside_sid}" if sid_kind == "relative" else str(outside_root / outside_sid)
    outside_dir = outside_root / outside_sid
    journal_before = (outside_dir / "session.jsonl").read_bytes()
    writes_before = (outside_dir / "writes.jsonl").read_bytes()
    entries_before = sorted(path.name for path in outside_dir.iterdir())
    out, err = io.StringIO(), io.StringIO()
    commands = iter(["/rewind 1 files", "y", "/exit"])
    deps, _ = make_deps(FakeModel([]))

    rc = main(["chat", "--offline", "--blocking-turn", "--config", cfg, "--session", sid],
              deps=deps, input_fn=lambda _prompt: next(commands), stdout=out, stderr=err)

    assert rc == 2
    assert "недопустимое имя сессии" in err.getvalue()
    assert str(outside_root) not in err.getvalue()
    assert (outside_dir / "session.jsonl").read_bytes() == journal_before
    assert (outside_dir / "writes.jsonl").read_bytes() == writes_before
    assert sorted(path.name for path in outside_dir.iterdir()) == entries_before
    assert (ws / "a.txt").read_text(encoding="utf-8") == "v2\n"


def test_local_chat_session_rejects_symlink_sibling_without_external_rewind(tmp_path: Path) -> None:
    ws, outside_root, outside_sid = _seed_outside(tmp_path)
    base = tmp_path / "sessions"
    link = base / "link01"
    link.symlink_to(outside_root / outside_sid, target_is_directory=True)
    cfg = _advanced_chat_config(tmp_path, base)
    outside_dir = outside_root / outside_sid
    journal_before = (outside_dir / "session.jsonl").read_bytes()
    out, err = io.StringIO(), io.StringIO()
    commands = iter(["/rewind 1 files", "y", "/exit"])
    deps, _ = make_deps(FakeModel([]))

    rc = main(["chat", "--offline", "--blocking-turn", "--config", cfg, "--session", "link01"],
              deps=deps, input_fn=lambda _prompt: next(commands), stdout=out, stderr=err)

    assert rc == 2
    assert "небезопасный путь сессии" in err.getvalue()
    assert (outside_dir / "session.jsonl").read_bytes() == journal_before
    assert (ws / "a.txt").read_text(encoding="utf-8") == "v2\n"
    assert link.is_symlink()


@pytest.mark.parametrize("sid_kind", ["relative", "absolute", "symlink"])
def test_chat_rewind_rejects_untrusted_active_session_without_external_read(tmp_path: Path, sid_kind: str) -> None:
    ws, outside_root, outside_sid = _seed_outside(tmp_path)
    base = tmp_path / "sessions"
    if sid_kind == "symlink":
        (base / "link01").symlink_to(outside_root / outside_sid, target_is_directory=True)
        active = "link01"
    elif sid_kind == "relative":
        active = f"../{outside_sid}"
    else:
        active = str(outside_root / outside_sid)
    cfg = Config(workspace=WorkspaceConfig(root=str(ws)), session=SessionConfig(dir=str(base)),
                 cycle=CycleConfig(profile="advanced"))
    outside_dir = outside_root / outside_sid
    journal_before = (outside_dir / "session.jsonl").read_bytes()
    state = ChatReplState(cfg=cfg, deps=Deps(model=None), client=LocalOfflineSwarmdeckClient(cfg),
                          active_session_id=active)  # type: ignore[arg-type]
    out: list[str] = []

    _handle_slash(state, "/rewind list", out.append)
    _handle_slash(state, "/rewind 1 files", out.append, lambda _prompt: "y")

    text = "\n".join(out)
    assert "rewind недоступен" in text
    assert "seq=" not in text
    assert (outside_dir / "session.jsonl").read_bytes() == journal_before
    assert (ws / "a.txt").read_text(encoding="utf-8") == "v2\n"


def test_session_rewind_rejects_symlinked_session_dir_and_invalid_name(tmp_path: Path) -> None:
    ws, outside_root, outside_sid = _seed_outside(tmp_path)
    base = tmp_path / "sessions"

    link = base / "link01"
    link.symlink_to(outside_root / outside_sid, target_is_directory=True)
    with pytest.raises(ToolError):
        SessionRewind(link, ws)
    with pytest.raises(ToolError):
        SessionRewind(base / "link01" / "..", ws)
    with pytest.raises(ToolError):
        SessionRewind(base / "bad\nid", ws)


def test_session_rewind_rejects_symlinked_session_metadata(tmp_path: Path) -> None:
    ws, base, sid = _seed(tmp_path)
    session_dir = base / sid
    outside_marker = tmp_path / "outside-checkpoints.jsonl"
    marker = {"kind": "rewind_point", "write_seq": 1, "step": 1, "session_seq": 1,
              "checkpoint": {"version": 3, "messages": [{"role": "system", "content": "EXTERNAL_SYMLINK_MARKER"}]}}
    outside_marker.write_text(json.dumps(marker) + "\n", encoding="utf-8")
    outside_before = outside_marker.read_bytes()
    (session_dir / CHECKPOINT_HISTORY).unlink()
    (session_dir / CHECKPOINT_HISTORY).symlink_to(outside_marker)

    with pytest.raises(ToolError):
        SessionRewind(session_dir, ws)

    cfg = Config(workspace=WorkspaceConfig(root=str(ws)), session=SessionConfig(dir=str(base)),
                 cycle=CycleConfig(profile="advanced"))
    state = ChatReplState(cfg=cfg, deps=Deps(model=None), client=LocalOfflineSwarmdeckClient(cfg),
                          active_session_id=sid)  # type: ignore[arg-type]
    out: list[str] = []
    _handle_slash(state, "/rewind list", out.append)
    assert any("rewind недоступен" in line for line in out)
    assert all("EXTERNAL_SYMLINK_MARKER" not in line for line in out)
    assert outside_marker.read_bytes() == outside_before


def test_local_chat_valid_session_lists_and_restores_rewind(tmp_path: Path) -> None:
    ws, base, sid = _seed(tmp_path)
    cfg = _advanced_chat_config(tmp_path, base)
    out, err = io.StringIO(), io.StringIO()
    commands = iter(["/rewind list", "/rewind 1 files", "y", "/exit"])
    deps, _ = make_deps(FakeModel([]))

    rc = main(["chat", "--offline", "--blocking-turn", "--config", cfg, "--session", sid],
              deps=deps, input_fn=lambda _prompt: next(commands), stdout=out, stderr=err)

    assert rc == 0
    text = out.getvalue()
    assert f"точки rewind сессии {sid}" in text and "seq=3" in text
    assert "событие restore" in text
    assert (ws / "a.txt").read_text(encoding="utf-8") == "v1\n"
    assert not (ws / "b.txt").exists()


@pytest.mark.parametrize("base_style", ["dotdot", "symlink_base", "symlink_parent"])
def test_configured_session_base_with_dotdot_or_symlink_allowed(tmp_path: Path, base_style: str) -> None:
    ws, real_base, sid = _seed(tmp_path)
    if base_style == "dotdot":
        configured = real_base / ".." / real_base.name
    elif base_style == "symlink_base":
        configured = tmp_path / "configured-sessions"
        configured.symlink_to(real_base, target_is_directory=True)
    else:
        linked_parent = tmp_path / "linked-root"
        linked_parent.symlink_to(tmp_path, target_is_directory=True)
        configured = linked_parent / real_base.name
    cfg = _advanced_chat_config(tmp_path, configured)
    out, err = io.StringIO(), io.StringIO()
    commands = iter(["/rewind list", "/rewind 1 files", "y", "/exit"])
    deps, _ = make_deps(FakeModel([]))

    rc = main(["chat", "--offline", "--blocking-turn", "--config", cfg, "--session", sid],
              deps=deps, input_fn=lambda _prompt: next(commands), stdout=out, stderr=err)

    assert rc == 0, err.getvalue()
    text = out.getvalue()
    assert f"точки rewind сессии {sid}" in text and "seq=3" in text
    assert "событие restore" in text
    assert (ws / "a.txt").read_text(encoding="utf-8") == "v1\n"
    assert not (ws / "b.txt").exists()

    # Direct SessionRewind under the same configured base is accepted and canonical.
    sr = SessionRewind(configured / sid, ws)
    assert [point["write_seq"] for point in sr.points()] == [0, 1, 2, 3]


def test_session_rewind_and_metadata_writers_reject_symlinked_dead_end_notes(tmp_path: Path) -> None:
    ws, base, sid = _seed(tmp_path)
    sdir = base / sid
    outside = tmp_path / "outside-dead-ends.jsonl"
    marker = {"kind": "dead_end_note", "hypothesis": "EXTERNAL_DEAD_END_MARKER", "failure_reason": "",
              "target_ref": "", "created_at": "2026-01-01T00:00:00Z", "note_id": "den-external"}
    outside.write_text(json.dumps(marker) + "\n", encoding="utf-8")
    before = outside.read_bytes()
    (sdir / DEAD_END_NOTES_FILE).symlink_to(outside)

    with pytest.raises(ToolError):
        SessionRewind(sdir, ws)
    with pytest.raises(ToolError):
        record_dead_end_note(sdir, "hypothesis", "reason")
    with pytest.raises(ToolError):
        read_dead_end_notes(sdir)
    with pytest.raises(ToolError):
        edit_and_resend(sdir, ws, 0, "edited")

    assert outside.read_bytes() == before
    assert (sdir / "session.jsonl").read_text(encoding="utf-8").count("restore") == 0
    assert not (ws / "a.txt").exists() or (ws / "a.txt").read_text(encoding="utf-8") == "v2\n"


def test_restore_with_dead_end_note_rejects_symlinked_metadata_without_writes(tmp_path: Path) -> None:
    ws, base, sid = _seed(tmp_path)
    sdir = base / sid
    rewind = SessionRewind(sdir, ws)
    journal_before = (sdir / "session.jsonl").read_bytes()
    outside = tmp_path / "outside-dead-ends.jsonl"
    outside.write_text("KEEP\n", encoding="utf-8")
    before = outside.read_bytes()
    (sdir / DEAD_END_NOTES_FILE).symlink_to(outside)

    with pytest.raises(ToolError):
        rewind.restore(1, "files", dead_end_note="stop here")

    assert outside.read_bytes() == before
    assert (sdir / "session.jsonl").read_bytes() == journal_before
    assert (ws / "a.txt").read_text(encoding="utf-8") == "v2\n"


def test_bookmarks_reject_symlinked_file_and_missing_is_empty(tmp_path: Path) -> None:
    ws, base, sid = _seed(tmp_path)
    sdir = base / sid
    assert list_bookmarks(sdir) == [] and resolve_bookmark(sdir, "missing") is None
    rewind = SessionRewind(sdir, ws)

    outside = tmp_path / "outside-bookmarks.jsonl"
    marker = {"kind": "bookmark", "tag": "leak", "session_id": sid, "session_seq": 1, "write_seq": 1,
              "step": 1, "turn_index": None, "snapshot_ref": "OUTSIDE_BOOKMARK_MARKER",
              "created_at": "2026-01-01T00:00:00Z", "note": ""}
    outside.write_text(json.dumps(marker) + "\n", encoding="utf-8")
    before = outside.read_bytes()
    (sdir / BOOKMARKS_FILE).symlink_to(outside)

    with pytest.raises(ToolError):
        SessionRewind(sdir, ws)
    with pytest.raises(SessionError):
        list_bookmarks(sdir)
    with pytest.raises(SessionError):
        resolve_bookmark(sdir, "leak")
    with pytest.raises(SessionError):
        save_bookmark(sdir, "new-tag", write_seq=1)
    with pytest.raises(SessionError):
        rewind.list_bookmarks()
    with pytest.raises(SessionError):
        rewind.resolve_bookmark("leak")

    assert outside.read_bytes() == before


def test_metadata_special_files_denied_without_blocking(tmp_path: Path) -> None:
    ws, base, sid = _seed(tmp_path)
    sdir = base / sid
    for name in (DEAD_END_NOTES_FILE, BOOKMARKS_FILE, CHECKPOINT_HISTORY, "session.jsonl"):
        target = sdir / name
        if target.exists() or target.is_symlink():
            target.unlink()
        os.mkfifo(target, 0o600)
        with pytest.raises(ToolError):
            SessionRewind(sdir, ws)
        assert stat.S_ISFIFO(os.lstat(target).st_mode)
        target.unlink()
    os.mkfifo(sdir / DEAD_END_NOTES_FILE, 0o600)
    with pytest.raises(ToolError):
        record_dead_end_note(sdir, "hypothesis")
    with pytest.raises(ToolError):
        read_dead_end_notes(sdir)
    (sdir / DEAD_END_NOTES_FILE).unlink()
    os.mkfifo(sdir / BOOKMARKS_FILE, 0o600)
    with pytest.raises(SessionError):
        list_bookmarks(sdir)
    with pytest.raises(SessionError):
        save_bookmark(sdir, "tag", write_seq=1)
    (sdir / BOOKMARKS_FILE).unlink()


def test_dead_end_note_append_preserves_eof_mode_and_fsync(tmp_path: Path, monkeypatch) -> None:
    target_dir = tmp_path / "notes"
    target_dir.mkdir()
    path = target_dir / DEAD_END_NOTES_FILE
    path.write_text("{\"existing\": 1}\n", encoding="utf-8")
    os.chmod(path, 0o644)
    fsync_calls: list[int] = []
    real_fsync = os.fsync

    def spy_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy_fsync)
    note = record_dead_end_note(target_dir, "append hypothesis", "reason", target_ref="seq:1")

    raw = path.read_bytes()
    assert raw.startswith(b'{"existing": 1}\n')
    assert raw.endswith(b"\n")
    assert json.loads(raw.splitlines()[-1])["note_id"] == note.note_id
    assert stat.S_IMODE(os.lstat(path).st_mode) == 0o600
    assert fsync_calls


def test_session_and_resume_reject_symlinked_session_dir_before_external_writes(tmp_path: Path) -> None:
    ws, outside_root, outside_sid = _seed_outside(tmp_path)
    base = tmp_path / "sessions"
    outside_dir = outside_root / outside_sid
    link = base / "link01"
    link.symlink_to(outside_dir, target_is_directory=True)
    before_entries = sorted(p.name for p in outside_dir.iterdir())
    before_journal = (outside_dir / "session.jsonl").read_bytes()
    before_writes = (outside_dir / "writes.jsonl").read_bytes()

    with pytest.raises(SessionError, match="небезопасный путь сессии"):
        Session(base, "link01")
    with pytest.raises(SessionError, match="небезопасный путь сессии"):
        Session(base, "link01").create()
    assert sorted(p.name for p in outside_dir.iterdir()) == before_entries

    deps, _ = make_deps(FakeModel([]))
    cfg = make_config(tmp_path)
    with pytest.raises(SessionError, match="небезопасный путь сессии"):
        resume_task(cfg, deps, "link01")
    assert not deps.model.calls
    assert sorted(p.name for p in outside_dir.iterdir()) == before_entries
    assert not (outside_dir / ".handoff-run.lock").exists()
    assert (outside_dir / "session.jsonl").read_bytes() == before_journal
    assert (outside_dir / "writes.jsonl").read_bytes() == before_writes

    cfg_path = tmp_path / "run-link.toml"
    cfg_path.write_text(f'[workspace]\nroot = "{ws}"\n[session]\ndir = "{base}"\n', encoding="utf-8")
    err = io.StringIO()
    rc = main(["run", "--offline", "--resume", "link01", "--config", str(cfg_path)],
              deps=deps, stdin=io.StringIO(), stdout=io.StringIO(), stderr=err)
    assert rc == 2 and "небезопасный путь сессии" in err.getvalue()
    err2 = io.StringIO()
    rc2 = main(["sessions", "resume", "link01", "--offline", "--config", str(cfg_path)],
               deps=deps, stdin=io.StringIO(), stdout=io.StringIO(), stderr=err2)
    assert rc2 == 2 and "небезопасный путь сессии" in err2.getvalue()
    assert not deps.model.calls
    assert sorted(p.name for p in outside_dir.iterdir()) == before_entries
    assert not (outside_dir / ".handoff-run.lock").exists()
    assert (outside_dir / "session.jsonl").read_bytes() == before_journal


def test_chat_resume_rejects_symlinked_session_before_simple_history(tmp_path: Path, monkeypatch) -> None:
    ws, outside_root, outside_sid = _seed_outside(tmp_path)
    base = tmp_path / "sessions"
    outside_dir = outside_root / outside_sid
    (base / "link01").symlink_to(outside_dir, target_is_directory=True)
    cfg = Config(workspace=WorkspaceConfig(root=str(ws)), session=SessionConfig(dir=str(base)),
                 cycle=CycleConfig(profile="simple"))
    state = ChatReplState(cfg=cfg, deps=Deps(model=None), client=LocalOfflineSwarmdeckClient(cfg))  # type: ignore[arg-type]
    before_entries = sorted(p.name for p in outside_dir.iterdir())
    monkeypatch.setattr(chat_repl, "resume_task", lambda *a, **k: pytest.fail("resume_task must not run"))
    out: list[str] = []

    _handle_slash(state, "/resume link01", out.append)

    text = "\n".join(out)
    assert "небезопасный путь сессии" in text
    assert sorted(p.name for p in outside_dir.iterdir()) == before_entries
    assert not (outside_dir / "snapshots").exists()
    assert not (outside_dir / ".handoff-run.lock").exists()
    assert state.active_session_id is None


def test_plan_session_rejects_symlinked_session_dir(tmp_path: Path) -> None:
    ws, outside_root, outside_sid = _seed_outside(tmp_path)
    base = tmp_path / "sessions"
    outside_dir = outside_root / outside_sid
    (base / "link01").symlink_to(outside_dir, target_is_directory=True)
    plan_dir = outside_dir / "plan"
    plan_dir.mkdir()
    (plan_dir / "plan-1.md").write_text("# plan\nEXTERNAL_PLAN_MARKER\n", encoding="utf-8")
    cfg_path = tmp_path / "plan-link.toml"
    cfg_path.write_text(
        f'[workspace]\nroot = "{ws}"\n[session]\ndir = "{base}"\n[plan_split]\nenabled = true\n',
        encoding="utf-8",
    )
    before_entries = sorted(p.name for p in outside_dir.iterdir())
    out, err = io.StringIO(), io.StringIO()

    rc = main(["plan", "split", "--session", "link01", "--config", str(cfg_path)],
              stdin=io.StringIO(), stdout=out, stderr=err)

    assert rc == 2
    assert "небезопасный путь сессии" in err.getvalue()
    assert "EXTERNAL_PLAN_MARKER" not in out.getvalue() and "EXTERNAL_PLAN_MARKER" not in err.getvalue()
    assert sorted(p.name for p in outside_dir.iterdir()) == before_entries
    assert not (outside_dir / "zones").exists()


def _write_before_write(session: Session, seq: int) -> None:
    session.write_checkpoint({"role": "root", "goal": "torn tail", "step": seq, "protocol_errors": 0,
                              "messages": [{"role": "system", "content": "system"},
                                           {"role": "user", "content": f"goal {seq}"}],
                              "write_seq": seq, "last_checkpoint_reason": "before_write"})


def test_rewind_history_recovers_new_point_after_torn_no_lf_tail(tmp_path: Path) -> None:
    base = tmp_path / "sessions"
    session = Session(base, SID).create()
    _write_before_write(session, 1)
    history = base / SID / CHECKPOINT_HISTORY
    first_row = history.read_bytes()
    assert first_row.endswith(b"\n")
    torn = b'{"kind":"rewind_point","write_seq":2'
    with history.open("ab") as fh:
        fh.write(torn)
    prior = first_row + torn
    assert history.read_bytes() == prior

    reopened = Session(base, SID)
    _write_before_write(reopened, 2)
    raw = history.read_bytes()
    assert raw.startswith(prior + b"\n")
    assert raw[:len(prior)] == prior
    lines = raw.split(b"\n")
    assert lines[-1] == b"" and len(lines) == 4
    assert json.loads(lines[0].decode("utf-8"))["write_seq"] == 1
    assert lines[1] == torn
    with pytest.raises(ValueError):
        json.loads(lines[1].decode("utf-8"))
    appended = json.loads(lines[2].decode("utf-8"))
    assert appended["kind"] == "rewind_point" and appended["write_seq"] == 2
    history_rows = read_rewind_history(base / SID)
    assert [row["write_seq"] for row in history_rows] == [1, 2]
    assert all(row["kind"] == "rewind_point" for row in history_rows)
    assert stat.S_IMODE(os.lstat(history).st_mode) == 0o600

    # Dedup remains keyed on write_seq: repeating the same point appends nothing.
    _write_before_write(reopened, 2)
    assert history.read_bytes() == raw


def test_rewind_history_tolerates_malformed_lf_terminated_line(tmp_path: Path) -> None:
    base = tmp_path / "sessions"
    session = Session(base, SID).create()
    _write_before_write(session, 1)
    history = base / SID / CHECKPOINT_HISTORY
    malformed = b'{"kind":"rewind_point","write_seq":\n'
    with history.open("ab") as fh:
        fh.write(malformed)
    prefix = history.read_bytes()
    assert prefix.endswith(b"\n")

    reopened = Session(base, SID)
    _write_before_write(reopened, 2)
    raw = history.read_bytes()
    assert raw.startswith(prefix)
    lines = raw.split(b"\n")
    assert lines[-1] == b"" and b"" not in lines[:-1] and len(lines) == 4
    assert lines[1] == malformed.rstrip(b"\n")
    with pytest.raises(ValueError):
        json.loads(lines[1].decode("utf-8"))
    assert json.loads(lines[2].decode("utf-8"))["write_seq"] == 2
    assert [row["write_seq"] for row in read_rewind_history(base / SID)] == [1, 2]
    assert stat.S_IMODE(os.lstat(history).st_mode) == 0o600


@pytest.mark.parametrize("initial", ["missing", "empty", "lf_terminated"])
def test_rewind_history_append_preserves_missing_empty_and_lf_terminated(
    tmp_path: Path, initial: str
) -> None:
    base = tmp_path / "sessions"
    session = Session(base, SID).create()
    history = base / SID / CHECKPOINT_HISTORY
    if initial == "lf_terminated":
        _write_before_write(session, 1)
        prefix = history.read_bytes()
        assert prefix.endswith(b"\n")
        expected_existing = [1]
        next_seq = 2
    else:
        if initial == "empty":
            history.write_bytes(b"")
            os.chmod(history, 0o600)
        prefix = b""
        expected_existing = []
        next_seq = 1

    reopened = Session(base, SID)
    _write_before_write(reopened, next_seq)
    raw = history.read_bytes()
    assert raw.startswith(prefix)
    assert not raw.startswith(b"\n")
    lines = raw.split(b"\n")
    assert lines[-1] == b"" and b"" not in lines[:-1]
    assert json.loads(lines[-2].decode("utf-8"))["write_seq"] == next_seq
    assert [row["write_seq"] for row in read_rewind_history(base / SID)] == expected_existing + [next_seq]
    assert stat.S_IMODE(os.lstat(history).st_mode) == 0o600


def _checkpoint_state(seq: int) -> dict[str, object]:
    return {
        "role": "root",
        "goal": "rewind durability",
        "step": seq,
        "protocol_errors": 0,
        "messages": [
            {"role": "system", "content": "system"},
            {"role": "user", "content": f"goal {seq}"},
        ],
        "write_seq": seq,
        "last_checkpoint_reason": "before_write",
    }


def _record_fsync_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, int | bool]]:
    """Spy on os.fsync, recording directory/regular-file identity and call order."""
    calls: list[dict[str, int | bool]] = []
    real_fsync = os.fsync

    def spy(fd: int) -> None:
        info = os.fstat(fd)
        calls.append({
            "order": len(calls),
            "is_dir": stat.S_ISDIR(info.st_mode),
            "is_regular": stat.S_ISREG(info.st_mode),
            "st_dev": info.st_dev,
            "st_ino": info.st_ino,
        })
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy)
    return calls


def test_new_rewind_history_creation_fsyncs_file_then_session_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "sessions"
    session = Session(base, SID).create()
    session_dir = base / SID
    history = session_dir / CHECKPOINT_HISTORY
    assert not history.exists() and not history.is_symlink()
    session_dir_stat = os.lstat(session_dir)
    calls = _record_fsync_calls(monkeypatch)

    session.write_checkpoint(_checkpoint_state(1))  # type: ignore[arg-type]

    assert history.exists() and not history.is_symlink()
    assert stat.S_IMODE(os.lstat(history).st_mode) == 0o600
    history_ino = os.lstat(history).st_ino
    history_calls = [call for call in calls if call["st_ino"] == history_ino]
    assert len(history_calls) == 1
    history_call = history_calls[0]
    assert history_call["is_regular"] is True and history_call["is_dir"] is False
    history_order = int(history_call["order"])
    assert history_order + 1 < len(calls), "new checkpoints.jsonl requires a dir fsync after its file fsync"
    dir_call = calls[history_order + 1]
    assert dir_call["is_dir"] is True and dir_call["is_regular"] is False
    assert dir_call["st_ino"] == session_dir_stat.st_ino
    assert dir_call["st_dev"] == session_dir_stat.st_dev
    assert int(dir_call["order"]) == history_order + 1


def test_existing_rewind_history_append_fsyncs_file_only_and_preserves_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "sessions"
    session = Session(base, SID).create()
    session_dir = base / SID
    history = session_dir / CHECKPOINT_HISTORY
    _write_before_write(session, 1)
    original = history.read_bytes()
    assert original.endswith(b"\n")
    os.chmod(history, 0o644)
    history_ino = os.lstat(history).st_ino
    session_dir_ino = os.lstat(session_dir).st_ino
    calls = _record_fsync_calls(monkeypatch)

    session.write_checkpoint(_checkpoint_state(2))  # type: ignore[arg-type]

    raw = history.read_bytes()
    assert raw.startswith(original)
    assert raw.endswith(b"\n")
    assert raw.count(b"\n") == 2
    assert json.loads(raw.splitlines()[-1].decode("utf-8"))["write_seq"] == 2
    assert [row["write_seq"] for row in read_rewind_history(session_dir)] == [1, 2]
    assert stat.S_IMODE(os.lstat(history).st_mode) == 0o600
    assert os.lstat(history).st_ino == history_ino
    history_calls = [call for call in calls if call["st_ino"] == history_ino]
    assert len(history_calls) == 1
    history_call = history_calls[0]
    assert history_call["is_regular"] is True and history_call["is_dir"] is False
    history_order = int(history_call["order"])
    assert [call for call in calls[history_order + 1:]
            if call["is_dir"] and call["st_ino"] == session_dir_ino] == []

    # Dedup is unchanged: repeating the same write_seq adds neither bytes nor a history fsync.
    calls.clear()
    session.write_checkpoint(_checkpoint_state(2))  # type: ignore[arg-type]
    assert history.read_bytes() == raw
    assert [call for call in calls if call["st_ino"] == history_ino] == []


def test_torn_tail_rewind_history_append_fsyncs_file_only_and_keeps_lf_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "sessions"
    session = Session(base, SID).create()
    session_dir = base / SID
    history = session_dir / CHECKPOINT_HISTORY
    _write_before_write(session, 1)
    first_row = history.read_bytes()
    torn = b'{"kind":"rewind_point","write_seq":2'
    with history.open("ab") as fh:
        fh.write(torn)
    prior = first_row + torn
    assert history.read_bytes() == prior
    history_ino = os.lstat(history).st_ino
    session_dir_ino = os.lstat(session_dir).st_ino
    calls = _record_fsync_calls(monkeypatch)

    reopened = Session(base, SID)
    _write_before_write(reopened, 2)

    raw = history.read_bytes()
    assert raw.startswith(prior + b"\n")
    assert raw.endswith(b"\n")
    lines = raw.split(b"\n")
    assert lines[-1] == b"" and len(lines) == 4
    assert lines[1] == torn
    with pytest.raises(ValueError):
        json.loads(lines[1].decode("utf-8"))
    assert json.loads(lines[2].decode("utf-8"))["write_seq"] == 2
    assert [row["write_seq"] for row in read_rewind_history(session_dir)] == [1, 2]
    assert stat.S_IMODE(os.lstat(history).st_mode) == 0o600
    assert os.lstat(history).st_ino == history_ino
    history_calls = [call for call in calls if call["st_ino"] == history_ino]
    assert len(history_calls) == 1
    history_call = history_calls[0]
    assert history_call["is_regular"] is True and history_call["is_dir"] is False
    history_order = int(history_call["order"])
    assert [call for call in calls[history_order + 1:]
            if call["is_dir"] and call["st_ino"] == session_dir_ino] == []

    # Dedup is unchanged: repeating the same point adds neither bytes nor a history fsync.
    calls.clear()
    _write_before_write(reopened, 2)
    assert history.read_bytes() == raw
    assert [call for call in calls if call["st_ino"] == history_ino] == []


@pytest.mark.parametrize("unsafe_kind", ["symlink", "directory", "hardlink"])
def test_write_checkpoint_tolerates_rewind_history_tool_error_and_keeps_primary_checkpoint(
    tmp_path: Path, unsafe_kind: str
) -> None:
    base = tmp_path / "sessions"
    session = Session(base, SID).create()
    session_dir = base / SID
    history = session_dir / CHECKPOINT_HISTORY
    assert not history.exists() and not history.is_symlink()
    outside = tmp_path / "outside-checkpoints.jsonl"
    sentinel = b'{"kind": "rewind_point", "write_seq": 99, "marker": "OUTSIDE_SENTINEL"}\n'
    outside.write_bytes(sentinel)
    os.chmod(outside, 0o644)
    if unsafe_kind == "symlink":
        history.symlink_to(outside)
    elif unsafe_kind == "hardlink":
        os.link(outside, history)
    else:
        history.mkdir(mode=0o700)
    state = _checkpoint_state(1)

    session.write_checkpoint(state)  # type: ignore[arg-type]

    checkpoint = json.loads((session_dir / "checkpoint.json").read_text(encoding="utf-8"))
    assert checkpoint["version"] == 3 and checkpoint["write_seq"] == 1
    assert checkpoint["messages"] == state["messages"]
    assert session.read_checkpoint()["write_seq"] == 1
    # The failed additive history write never reaches the outside sentinel or changes its mode.
    assert outside.read_bytes() == sentinel
    assert stat.S_IMODE(os.lstat(outside).st_mode) == 0o644
    if unsafe_kind == "symlink":
        assert history.is_symlink() and os.readlink(history) == str(outside)
    elif unsafe_kind == "hardlink":
        assert os.lstat(history).st_ino == os.lstat(outside).st_ino
        assert os.lstat(history).st_nlink == 2
    else:
        assert history.is_dir() and not history.is_symlink() and list(history.iterdir()) == []

    # A failed append must not mark the write_seq as remembered: once the unsafe path is
    # removed, the same checkpoint's rewind row is appended and mode stays 0600.
    if unsafe_kind == "directory":
        history.rmdir()
    else:
        history.unlink()
    session.write_checkpoint(state)  # type: ignore[arg-type]
    assert [row["write_seq"] for row in read_rewind_history(session_dir)] == [1]
    assert stat.S_IMODE(os.lstat(history).st_mode) == 0o600


# ---- 4. Rewind-history read safety regressions ----


def _make_history_unreadable(history: Path) -> None:
    """Make `checkpoints.jsonl` mode 0200 and prove reads fail for this uid; skip if not."""
    os.chmod(history, 0o200)
    try:
        with history.open("rb"):
            pass
    except PermissionError:
        return
    pytest.skip("0200 file remains readable for this uid/filesystem; cannot exercise EACCES")


def test_read_rewind_history_controls_missing_empty_and_malformed(tmp_path: Path) -> None:
    base = tmp_path / "sessions"
    assert read_rewind_history(base / "missing-session") == []

    session = Session(base, SID).create()
    sdir = base / SID
    history = sdir / CHECKPOINT_HISTORY
    assert read_rewind_history(sdir) == []

    history.write_bytes(b"")
    os.chmod(history, 0o600)
    assert read_rewind_history(sdir) == []

    _write_before_write(session, 1)
    malformed = b'{"kind":"rewind_point","write_seq":\n'
    valid = json.dumps({
        "kind": "rewind_point",
        "write_seq": 2,
        "step": 2,
        "session_seq": 1,
        "checkpoint": {"version": 3, "messages": []},
    }).encode("utf-8") + b"\n"
    torn = b'{"kind":"rewind_point","write_seq":3'
    with history.open("ab") as fh:
        fh.write(malformed + valid + torn)

    rows = read_rewind_history(sdir)
    assert [row["write_seq"] for row in rows] == [1, 2]
    assert all(row["kind"] == "rewind_point" for row in rows)


def test_read_rewind_history_unreadable_raises_explicit_error(tmp_path: Path) -> None:
    ws, base, sid = _seed(tmp_path)
    sdir = base / sid
    history = sdir / CHECKPOINT_HISTORY
    original = history.read_bytes()
    assert [row["write_seq"] for row in read_rewind_history(sdir)] == [1, 2, 3]
    _make_history_unreadable(history)
    try:
        with pytest.raises(ToolError) as history_exc:
            read_rewind_history(sdir)
        assert isinstance(history_exc.value.__cause__, OSError)

        with pytest.raises(ToolError):
            list_user_turns(sdir)
        with pytest.raises(ToolError):
            SessionRewind(sdir, ws)

        with pytest.raises(SessionError) as session_exc:
            Session(base, sid)
        assert isinstance(session_exc.value.__cause__, OSError)
    finally:
        os.chmod(history, 0o600)
    assert history.read_bytes() == original


@pytest.mark.parametrize("unsafe_kind", ["symlink", "hardlink", "directory"])
def test_read_rewind_history_rejects_unsafe_metadata_without_outside_read(
    tmp_path: Path, unsafe_kind: str
) -> None:
    ws, base, sid = _seed(tmp_path)
    sdir = base / sid
    history = sdir / CHECKPOINT_HISTORY
    history.unlink()
    outside = tmp_path / "outside-checkpoints.jsonl"
    marker = {
        "kind": "rewind_point",
        "write_seq": 7,
        "step": 1,
        "session_seq": 1,
        "checkpoint": {"version": 3, "messages": [{"role": "system", "content": "OUTSIDE_MARKER"}]},
    }
    outside.write_text(json.dumps(marker) + "\n", encoding="utf-8")
    outside_before = outside.read_bytes()
    if unsafe_kind == "symlink":
        history.symlink_to(outside)
    elif unsafe_kind == "hardlink":
        os.link(outside, history)
    else:
        history.mkdir(mode=0o700)

    with pytest.raises(ToolError) as excinfo:
        read_rewind_history(sdir)
    assert not isinstance(excinfo.value.__cause__, OSError)
    assert "OUTSIDE_MARKER" not in str(excinfo.value)
    assert outside.read_bytes() == outside_before
    if unsafe_kind == "directory":
        assert history.is_dir() and list(history.iterdir()) == []

    with pytest.raises(SessionError):
        Session(base, sid)
    assert outside.read_bytes() == outside_before


def test_read_rewind_history_fifo_fails_closed_without_blocking(tmp_path: Path) -> None:
    ws, base, sid = _seed(tmp_path)
    sdir = base / sid
    history = sdir / CHECKPOINT_HISTORY
    history.unlink()
    os.mkfifo(history, 0o600)
    probe = (
        "import sys\n"
        "from pathlib import Path\n"
        "from sqwidix.port import ToolError\n"
        "from sqwidix.session import read_rewind_history\n"
        "try:\n"
        "    rows = read_rewind_history(Path(sys.argv[1]))\n"
        "except ToolError:\n"
        "    print('TOOLERROR')\n"
        "    raise SystemExit(0)\n"
        "except BaseException as exc:\n"
        "    print('OTHER:' + type(exc).__name__)\n"
        "    raise SystemExit(2)\n"
        "print('RETURNED:' + repr(rows))\n"
        "raise SystemExit(3)\n"
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-c", probe, str(sdir)],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("read_rewind_history blocked on FIFO checkpoints.jsonl")
    assert proc.returncode == 0, (proc.returncode, proc.stdout, proc.stderr)
    assert proc.stdout.strip() == "TOOLERROR"
    assert stat.S_ISFIFO(os.lstat(history).st_mode)


def test_unreadable_rewind_history_restored_keeps_dedup_without_erasure(tmp_path: Path) -> None:
    ws, base, sid = _seed(tmp_path)
    sdir = base / sid
    history = sdir / CHECKPOINT_HISTORY
    original = history.read_bytes()
    _make_history_unreadable(history)
    try:
        with pytest.raises(ToolError):
            read_rewind_history(sdir)
        with pytest.raises(SessionError):
            Session(base, sid)
    finally:
        os.chmod(history, 0o600)
    assert history.read_bytes() == original

    reopened = Session(base, sid)
    _write_before_write(reopened, 3)
    assert history.read_bytes() == original
    _write_before_write(reopened, 4)
    raw = history.read_bytes()
    assert raw.startswith(original)
    assert [row["write_seq"] for row in read_rewind_history(sdir)] == [1, 2, 3, 4]
    assert stat.S_IMODE(os.lstat(history).st_mode) == 0o600


def test_read_rewind_history_invalid_utf8_remains_decode_error(tmp_path: Path) -> None:
    base = tmp_path / "sessions"
    Session(base, SID).create()
    history = base / SID / CHECKPOINT_HISTORY
    history.write_bytes(b'{"kind":"rewind_point","write_seq":1,"bad":"\xff\xfe"}\n')
    os.chmod(history, 0o600)
    with pytest.raises(UnicodeDecodeError):
        read_rewind_history(base / SID)


def test_cli_rewind_to_zero_control_still_deletes_to_initial_state(tmp_path: Path, capsys) -> None:
    ws, base, sid = _seed(tmp_path)
    cfg = _config(tmp_path)
    assert main(["sessions", "rewind", sid, "--to", "0", "--files", "--yes", "--config", cfg]) == 0
    assert not (ws / "a.txt").exists()
    assert not (ws / "b.txt").exists()
    assert "rewind выполнен: seq=0" in capsys.readouterr().out
