"""S132-12 / S135-08 / S135-09: session rewind points, three restore modes and append-only forks."""

from __future__ import annotations

import json
from pathlib import Path

from conftest import FakeModel, act, make_config, make_deps
from sqwidix.cli import main
from sqwidix.config import Config, CycleConfig, SessionConfig, WorkspaceConfig
from sqwidix.loop import Deps, run_task
from sqwidix.rewind import SessionRewind
from sqwidix.session import CHECKPOINT_HISTORY, Session, read_rewind_history
from sqwidix.tui import LocalOfflineSwarmdeckClient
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
