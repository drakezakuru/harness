"""Серверный рантайм: запуск задачи, копирование/манифест/результат, RunResult и скачивание результата.

Все `chat`, HTTP-сервер и runner здесь — детерминированные фикстуры; файлы настоящие (tmp_path).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import sqwidix.server_runtime as sr
from conftest import act
from sqwidix.config import Config, SessionConfig, WorkspaceConfig
from sqwidix.owner_client import HttpSwarmdeckClient, OwnerClientError, RunResult
from sqwidix.profile import ServerProfile
from sqwidix.server_model import ServerChatReply
from sqwidix.server_runtime import (
    ResultSet, ServerRunReport, ServerRuntimeError, compute_result, copy_tree, run_server_task, tree_manifest,
)
from sqwidix.sync_transport import RunResultDownload, TransportError, download_run_result
from sqwidix.workspace_manifest import ManifestEntry, canonical_bytes, digest_of_bytes


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def put(root: Path, rel: str, data: bytes, mode: int = 0o644) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.chmod(path, mode)
    return path


class Script:
    """Детерминированная фикстура chat: ответы по очереди, счётчик вызовов."""

    def __init__(self, texts, tokens=(3, 4)):
        self.texts, self.tokens, self.calls = list(texts), tokens, 0

    def __call__(self, messages):
        self.calls += 1
        if not self.texts:
            raise AssertionError("лишний вызов модели")
        return ServerChatReply(self.texts.pop(0), *self.tokens)


# --- run_server_task ----------------------------------------------------------------------------------

def dirs(tmp_path):
    work, sessions = tmp_path / "work", tmp_path / "sessions"
    work.mkdir()
    return work, sessions


def test_run_writes_file_and_finishes_input_snapshot_untouched(tmp_path):
    inp = tmp_path / "input"
    put(inp, "a.txt", b"old")
    work = tmp_path / "work"
    copy_tree(inp, work)
    chat = Script([act("write", path="new/b.txt", content="привет"), act("write", path="a.txt", content="changed"),
                   act("finish", summary="готово", limitations="нет")])
    report = run_server_task(goal="сделай", role="coder", workdir=work, session_dir=tmp_path / "sessions",
                             session_id="run-1", chat=chat, allow_write=True, confirm=lambda *_: True)
    assert isinstance(report, ServerRunReport)
    assert (report.stop_reason, report.partial, report.summary, report.steps) == ("finish", False, "готово", 3)
    assert (report.model_calls, report.unknown_usage_calls, report.session, report.limitations) == (3, 0, "run-1", "нет")
    assert (work / "new" / "b.txt").read_text(encoding="utf-8") == "привет"
    assert (work / "a.txt").read_text() == "changed"
    assert (inp / "a.txt").read_bytes() == b"old" and not (inp / "new").exists()
    assert (tmp_path / "sessions" / "run-1" / "session.jsonl").exists()


def test_run_reports_unknown_usage_and_no_local_money(tmp_path):
    work, sessions = dirs(tmp_path)
    chat = Script([act("finish", summary="ok")], tokens=(None, None))
    report = run_server_task(goal="g", role="researcher", workdir=work, session_dir=sessions, session_id="r", chat=chat)
    assert (report.stop_reason, report.model_calls, report.unknown_usage_calls) == ("finish", 1, 1)
    assert not hasattr(report, "usd")


def test_researcher_cannot_write(tmp_path):
    work, sessions = dirs(tmp_path)
    chat = Script([act("write", path="x.txt", content="1"), act("finish", summary="ok", partial=True)])
    run_server_task(goal="g", role="researcher", workdir=work, session_dir=sessions, session_id="r", chat=chat)
    assert not (work / "x.txt").exists()


@pytest.mark.parametrize("role", ["lead", "browser", "", "root", "../coder"])
def test_roles_other_than_coder_and_researcher_are_rejected_before_any_effect(tmp_path, role):
    work, sessions = dirs(tmp_path)
    chat = Script([])
    with pytest.raises(ServerRuntimeError, match="role_not_allowed"):
        run_server_task(goal="g", role=role, workdir=work, session_dir=sessions, session_id="r", chat=chat)
    assert chat.calls == 0 and not sessions.exists()


def test_should_stop_true_from_the_start_never_calls_the_model(tmp_path):
    work, sessions = dirs(tmp_path)
    chat = Script([])
    report = run_server_task(goal="g", role="coder", workdir=work, session_dir=sessions, session_id="r", chat=chat,
                             should_stop=lambda: True)
    assert (report.stop_reason, report.partial, report.model_calls) == ("stopped", True, 0) and chat.calls == 0


def test_should_stop_midway_prevents_further_model_calls(tmp_path):
    work, sessions = dirs(tmp_path)
    chat = Script([act("write", path="a.txt", content="1"), act("write", path="b.txt", content="2"),
                   act("finish", summary="ok")])
    report = run_server_task(goal="g", role="coder", workdir=work, session_dir=sessions, session_id="r", chat=chat,
                             should_stop=lambda: chat.calls >= 1, allow_write=True, confirm=lambda *_: True)
    assert (report.stop_reason, report.partial) == ("stopped", True)
    assert chat.calls == 1 and report.model_calls == 1
    assert not (work / "a.txt").exists() and not (work / "b.txt").exists()


def test_should_stop_after_committed_write_prevents_second_model_call(tmp_path):
    work, sessions = dirs(tmp_path)
    first = work / "a.txt"
    chat = Script([act("write", path="a.txt", content="1"), act("write", path="b.txt", content="2")])
    report = run_server_task(goal="g", role="coder", workdir=work, session_dir=sessions, session_id="r", chat=chat,
                             should_stop=first.exists, allow_write=True, confirm=lambda *_: True)
    assert (report.stop_reason, report.partial, report.model_calls) == ("stopped", True, 1)
    assert first.read_text() == "1" and not (work / "b.txt").exists()


def test_failing_should_stop_hook_stops_fail_closed(tmp_path):
    work, sessions = dirs(tmp_path)

    def boom():
        raise RuntimeError("lease lookup failed")

    chat = Script([])
    report = run_server_task(goal="g", role="coder", workdir=work, session_dir=sessions, session_id="r", chat=chat,
                             should_stop=boom)
    assert report.stop_reason == "stopped" and chat.calls == 0


def test_max_steps_soft_limit_gives_partial_without_money_limits(tmp_path):
    work, sessions = dirs(tmp_path)
    chat = Script([act("write", path="a.txt", content="1"), act("finish", summary="частично", partial=True)])
    report = run_server_task(goal="g", role="coder", workdir=work, session_dir=sessions, session_id="r", chat=chat,
                             max_steps=1, allow_write=True, confirm=lambda *_: True)
    assert (report.stop_reason, report.partial) == ("steps", True)


def test_model_refusal_in_runtime_is_model_error(tmp_path):
    from sqwidix.server_model import ServerModelRefused
    work, sessions = dirs(tmp_path)

    def chat(messages):
        raise ServerModelRefused("budget")

    report = run_server_task(goal="g", role="coder", workdir=work, session_dir=sessions, session_id="r", chat=chat)
    assert (report.stop_reason, report.partial, report.model_calls) == ("model_error", True, 0)


def test_refusal_after_requested_stop_is_quiet_stopped_without_breakage(tmp_path):
    from sqwidix.server_model import ServerModelRefused
    from sqwidix.session import describe_step
    work, sessions = dirs(tmp_path)
    state = {"calls": 0, "stop": False}
    marker = "private_refusal_MARKER_9f3"

    def chat(messages):
        state["calls"] += 1
        state["stop"] = True
        raise ServerModelRefused(marker)  # причину не проверяем: важно только, запрошена ли остановка

    report = run_server_task(goal="g", role="coder", workdir=work, session_dir=sessions, session_id="r", chat=chat,
                             should_stop=lambda: state["stop"])
    rows = [json.loads(line) for line in (sessions / "r" / "session.jsonl").read_text(encoding="utf-8").splitlines()]
    kinds = [row.get("kind") for row in rows]
    assert (report.stop_reason, report.partial, report.model_calls) == ("stopped", True, 0)
    assert state["calls"] == 1 and rows[-1]["kind"] == "report" and rows[-1]["stop_reason"] == "stopped"
    assert kinds.count("breakage_report") == 0 and describe_step(rows[-1])[0] == "agent_report"
    assert marker not in json.dumps(rows, ensure_ascii=False) and marker not in report.summary


def test_refusal_without_requested_stop_stays_fatal_with_breakage(tmp_path):
    from sqwidix.server_model import ServerModelRefused
    work, sessions = dirs(tmp_path)
    marker = "private_refusal_MARKER_9f3"

    def chat(messages):
        raise ServerModelRefused(marker)

    report = run_server_task(goal="g", role="coder", workdir=work, session_dir=sessions, session_id="r", chat=chat)
    rows = [json.loads(line) for line in (sessions / "r" / "session.jsonl").read_text(encoding="utf-8").splitlines()]
    kinds = [row.get("kind") for row in rows]
    assert (report.stop_reason, report.partial, report.model_calls) == ("model_error", True, 0)
    assert "report" in kinds and "breakage_report" in kinds and rows[-1]["kind"] == "breakage_report"
    assert "server refused the model call" in report.summary
    assert marker not in json.dumps(rows, ensure_ascii=False) and marker not in report.summary


def test_deps_stop_after_model_default_stays_false_for_ordinary_execution():
    import dataclasses
    from sqwidix.loop import Deps

    assert next(f for f in dataclasses.fields(Deps) if f.name == "stop_after_model").default is False


def test_session_must_not_overlap_workdir_and_bad_arguments(tmp_path):
    work, _ = dirs(tmp_path)
    chat = Script([])
    for session in (work / "s", tmp_path):
        with pytest.raises(ServerRuntimeError, match="session_overlaps_workdir"):
            run_server_task(goal="g", role="coder", workdir=work, session_dir=session, session_id="r", chat=chat)
    with pytest.raises(ServerRuntimeError, match="bad_workdir"):
        run_server_task(goal="g", role="coder", workdir=tmp_path / "missing", session_dir=tmp_path / "s", session_id="r", chat=chat)
    with pytest.raises(ServerRuntimeError, match="bad_max_steps"):
        run_server_task(goal="g", role="coder", workdir=work, session_dir=tmp_path / "s", session_id="r", chat=chat, max_steps=0)
    with pytest.raises(ServerRuntimeError, match="bad_session"):
        run_server_task(goal="g", role="coder", workdir=work, session_dir=tmp_path / "s", session_id="../x", chat=chat)
    assert chat.calls == 0


@pytest.mark.parametrize("escape", ["absolute", "parent", "symlink", "hardlink"])
@pytest.mark.parametrize("resuming", [False, True])
def test_outside_tool_bytes_never_reach_next_model_input(tmp_path, escape, resuming):
    work, sessions = dirs(tmp_path)
    outside = tmp_path / "synthetic-outside.txt"
    marker = "SYNTHETIC_OUTSIDE_NEVER_IN_MODEL_CONTEXT"
    outside.write_text(marker)
    path = str(outside) if escape == "absolute" else "../synthetic-outside.txt"
    if escape in ("symlink", "hardlink"):
        path = "linked.txt"
        if escape == "symlink":
            (work / path).symlink_to(outside)
        else:
            os.link(outside, work / path)
    if resuming:
        stopped = run_server_task(goal="g", role="coder", workdir=work, session_dir=sessions,
                                  session_id="r", chat=Script([]), should_stop=lambda: True)
        assert stopped.stop_reason == "stopped"
    calls = []
    script = [act("read", path=path), act("finish", summary="done")]
    def chat(messages):
        calls.append([dict(m) for m in messages])
        return ServerChatReply(script.pop(0), 1, 1)
    report = run_server_task(goal="g", role="coder", workdir=work, session_dir=sessions,
                             session_id="r", chat=chat, resume=resuming)
    assert report.stop_reason == "finish" and len(calls) == 2
    assert marker not in json.dumps(calls, ensure_ascii=False)
    assert "Ошибка инструмента" in calls[1][-1]["content"]
    assert marker not in (sessions / "r" / "transcript.jsonl").read_text()
    checkpoint = json.loads((sessions / "r" / "checkpoint.json").read_text())
    assert checkpoint["finished"] is True
    assert marker not in json.dumps(checkpoint)


def test_runtime_checkpoint_io_is_separate_from_tools_on_resume(tmp_path):
    work, sessions = dirs(tmp_path)
    checkpoint_path = sessions / "r" / "checkpoint.json"
    first = Script([act("write", path="normal.txt", content="first")])
    stopped = run_server_task(goal="g", role="coder", workdir=work, session_dir=sessions,
                              session_id="r", chat=first, should_stop=lambda: first.calls >= 1, allow_write=True, confirm=lambda *_: True)
    assert stopped.stop_reason == "stopped" and checkpoint_path.exists()
    script = Script([act("write", path=str(checkpoint_path), content="model overwrite"),
                     act("write", path="normal.txt", content="resumed"), act("finish", summary="ok")])
    report = run_server_task(goal="g", role="coder", workdir=work, session_dir=sessions,
                             session_id="r", chat=script, resume=True, allow_write=True, confirm=lambda *_: True)
    assert report.stop_reason == "finish"
    assert (work / "normal.txt").read_text() == "resumed"
    assert json.loads(checkpoint_path.read_text())["finished"] is True


# --- tree_manifest / copy_tree ----------------------------------------------------------------------

BINARY = bytes(range(256)) * 300 + b"\x00\xff"


def test_tree_manifest_is_sorted_regular_files_with_permission_bits(tmp_path):
    root = tmp_path / "t"
    put(root, "z.txt", b"z", 0o600)
    put(root, "a/b.bin", BINARY, 0o755)
    put(root, "a/a.txt", b"", 0o644)
    (root / "emptydir").mkdir()
    entries = tree_manifest(root)
    assert [e.path for e in entries] == ["a/a.txt", "a/b.bin", "z.txt"]
    assert entries[0] == ManifestEntry("a/a.txt", 0, sha(b""), 0o644)
    assert entries[1] == ManifestEntry("a/b.bin", len(BINARY), sha(BINARY), 0o755)
    assert entries[2].mode == 0o600


def test_tree_manifest_fails_closed_on_symlink_hardlink_and_special(tmp_path):
    for kind in ("symlink", "dirlink", "hardlink", "fifo"):
        root = tmp_path / kind
        put(root, "ok.txt", b"ok")
        if kind == "symlink":
            (root / "l").symlink_to(root / "ok.txt")
        elif kind == "dirlink":
            (root / "d").symlink_to(tmp_path)
        elif kind == "hardlink":
            os.link(root / "ok.txt", root / "h")
        else:
            os.mkfifo(root / "p")
        with pytest.raises(ServerRuntimeError, match="unsafe_entry"):
            tree_manifest(root)


def test_tree_manifest_rejects_symlinked_root_and_missing_root(tmp_path):
    real = tmp_path / "real"
    put(real, "a", b"1")
    (tmp_path / "link").symlink_to(real)
    with pytest.raises(ServerRuntimeError, match="unsafe_entry"):
        tree_manifest(tmp_path / "link")
    with pytest.raises(ServerRuntimeError, match="not_a_directory"):
        tree_manifest(tmp_path / "missing")


def test_tree_manifest_rejects_paths_the_manifest_contract_refuses(tmp_path):
    root = tmp_path / "t"
    put(root, "bad:name", b"1")
    with pytest.raises(ServerRuntimeError, match="invalid_path"):
        tree_manifest(root)


def test_copy_tree_copies_bytes_modes_and_nested_dirs(tmp_path):
    src = tmp_path / "src"
    put(src, "a.txt", b"hello", 0o640)
    put(src, "d/e/f.bin", BINARY, 0o755)
    put(src, "d/ro.txt", b"ro", 0o444)
    dst = tmp_path / "out" / "dst"
    copy_tree(src, dst)
    assert tree_manifest(dst) == tree_manifest(src)
    assert (dst / "d/e/f.bin").read_bytes() == BINARY
    assert os.stat(dst / "d/e/f.bin").st_mode & 0o777 == 0o755
    assert os.stat(dst / "d/ro.txt").st_mode & 0o777 == 0o444
    assert os.stat(dst / "d").st_mode & 0o777 == 0o700
    # копия независима: правка копии не трогает исходник
    (dst / "a.txt").write_bytes(b"changed")
    assert (src / "a.txt").read_bytes() == b"hello"


def test_copy_tree_refuses_existing_destination_and_leaves_it_alone(tmp_path):
    src = tmp_path / "src"
    put(src, "a.txt", b"1")
    dst = tmp_path / "dst"
    dst.mkdir()
    put(dst, "keep.txt", b"keep")
    with pytest.raises(ServerRuntimeError, match="destination_exists"):
        copy_tree(src, dst)
    assert [p.name for p in dst.iterdir()] == ["keep.txt"]
    with pytest.raises(ServerRuntimeError, match="destination_exists"):
        copy_tree(src, src)
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "nowhere")
    with pytest.raises(ServerRuntimeError, match="destination_exists"):
        copy_tree(src, dangling)


def test_copy_tree_rejects_symlink_without_following_and_creates_no_destination(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP")
    src = tmp_path / "src"
    put(src, "a.txt", b"1")
    (src / "leak").symlink_to(secret)
    dst = tmp_path / "dst"
    with pytest.raises(ServerRuntimeError, match="unsafe_entry"):
        copy_tree(src, dst)
    assert not dst.exists()


def test_copy_tree_empty_source_creates_empty_destination(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "emptydir").mkdir()
    copy_tree(src, tmp_path / "dst")
    assert list((tmp_path / "dst").iterdir()) == []


# --- compute_result ---------------------------------------------------------------------------------

def make_input(tmp_path):
    inp = tmp_path / "input"
    put(inp, "keep.txt", b"keep")
    put(inp, "mod.txt", b"before")
    put(inp, "gone.txt", b"gone")
    put(inp, "sub/bin.dat", BINARY)
    put(inp, "script.sh", b"#!/bin/sh\n", 0o644)
    before = tree_manifest(inp)
    work = tmp_path / "work"
    copy_tree(inp, work)
    return inp, work, before


def test_compute_result_modified_added_deleted_binary_and_mode(tmp_path):
    inp, work, before = make_input(tmp_path)
    (work / "mod.txt").write_bytes(b"after")
    (work / "gone.txt").unlink()
    put(work, "new/deep/added.bin", b"\x00\x01\xfe\xff" * 1000, 0o750)
    (work / "sub" / "bin.dat").write_bytes(BINARY[::-1])
    os.chmod(work / "script.sh", 0o755)  # только режим
    out = tmp_path / "pub"
    result = compute_result(before, work, out)
    assert isinstance(result, ResultSet)
    assert [e.path for e in result.files] == ["mod.txt", "new/deep/added.bin", "script.sh", "sub/bin.dat"]
    assert result.deleted == ("gone.txt",)
    by_path = {e.path: e for e in result.files}
    assert by_path["script.sh"].mode == 0o755 and by_path["new/deep/added.bin"].mode == 0o750
    assert (out / "mod.txt").read_bytes() == b"after"
    assert (out / "sub/bin.dat").read_bytes() == BINARY[::-1]
    assert (out / "script.sh").read_bytes() == b"#!/bin/sh\n" and os.stat(out / "script.sh").st_mode & 0o777 == 0o755
    assert not (out / "keep.txt").exists() and not (out / "gone.txt").exists()
    # манифест = ровно то, что лежит в out_dir
    assert result.files == tree_manifest(out)
    assert result.digest == digest_of_bytes(canonical_bytes(result.files))
    assert result.total_bytes == sum(e.size for e in result.files)
    # входной снимок не тронут
    assert tree_manifest(inp) == before


def test_mode_only_change_is_a_result_file(tmp_path):
    _, work, before = make_input(tmp_path)
    os.chmod(work / "keep.txt", 0o600)
    result = compute_result(before, work, tmp_path / "pub")
    assert [(e.path, e.mode) for e in result.files] == [("keep.txt", 0o600)] and result.deleted == ()
    assert (tmp_path / "pub" / "keep.txt").read_bytes() == b"keep"


def test_empty_result_is_valid_and_has_the_empty_manifest_digest(tmp_path):
    _, work, before = make_input(tmp_path)
    out = tmp_path / "pub"
    result = compute_result(before, work, out)
    assert result.files == () and result.deleted == () and result.total_bytes == 0
    assert result.digest == digest_of_bytes(b"[]") == sha(b"[]")
    assert out.is_dir() and list(out.iterdir()) == []


def test_only_deletions_still_has_empty_files_and_deleted_list(tmp_path):
    _, work, before = make_input(tmp_path)
    (work / "gone.txt").unlink()
    (work / "sub" / "bin.dat").unlink()
    result = compute_result(before, work, tmp_path / "pub")
    assert result.files == () and result.deleted == ("gone.txt", "sub/bin.dat")


def test_compute_result_refuses_existing_out_dir_and_unsafe_workdir(tmp_path):
    _, work, before = make_input(tmp_path)
    (tmp_path / "pub").mkdir()
    with pytest.raises(ServerRuntimeError, match="destination_exists"):
        compute_result(before, work, tmp_path / "pub")
    (work / "link").symlink_to(tmp_path / "input" / "keep.txt")
    with pytest.raises(ServerRuntimeError, match="unsafe_entry"):
        compute_result(before, work, tmp_path / "pub2")
    assert not (tmp_path / "pub2").exists()
    os.link(tmp_path / "input" / "keep.txt", work / "hl")  # hardlink на файл входного снимка
    (work / "link").unlink()
    with pytest.raises(ServerRuntimeError, match="unsafe_entry"):
        compute_result(before, work, tmp_path / "pub3")


def test_compute_result_rejects_invalid_before_manifest(tmp_path):
    _, work, _ = make_input(tmp_path)
    bad = [ManifestEntry("../x", 1, sha(b"x"), 0o644)]
    with pytest.raises(ServerRuntimeError, match="invalid_before_manifest"):
        compute_result(bad, work, tmp_path / "pub")


def test_file_changed_between_scan_and_copy_is_detected_and_nothing_published(tmp_path, monkeypatch):
    _, work, before = make_input(tmp_path)
    (work / "mod.txt").write_bytes(b"after")
    target = work / "mod.txt"

    def racing_hook(path):
        if Path(path) == target:
            target.write_bytes(b"after, but now much longer content")

    monkeypatch.setattr(sr, "_before_copy", racing_hook)
    out = tmp_path / "pub"
    with pytest.raises(ServerRuntimeError, match="changed_during_copy"):
        compute_result(before, work, out)
    assert not out.exists()


def test_same_size_change_during_copy_is_detected_by_hash(tmp_path, monkeypatch):
    _, work, before = make_input(tmp_path)
    (work / "mod.txt").write_bytes(b"after")
    target = work / "mod.txt"
    monkeypatch.setattr(sr, "_before_copy", lambda p: target.write_bytes(b"AFTER") if Path(p) == target else None)
    with pytest.raises(ServerRuntimeError, match="changed_during_copy"):
        compute_result(before, work, tmp_path / "pub")
    assert not (tmp_path / "pub").exists()


def test_file_changing_while_read_is_detected(tmp_path, monkeypatch):
    _, work, before = make_input(tmp_path)
    (work / "mod.txt").write_bytes(b"x" * 200_000)
    real_read = sr._read_chunk
    state = {"armed": False, "reads": 0}
    monkeypatch.setattr(sr, "_before_copy", lambda p: state.update(armed=True))

    def reading(fd, size):
        # после скана (armed) на втором чтении блока копирования дописываем хвост: размер и хеш уезжают от скана
        if state["armed"]:
            state["reads"] += 1
            if state["reads"] == 2:
                with open(work / "mod.txt", "ab") as fh:
                    fh.write(b"tail")
        return real_read(fd, size)

    monkeypatch.setattr(sr, "_read_chunk", reading)
    with pytest.raises(ServerRuntimeError, match="changed_during"):
        compute_result(before, work, tmp_path / "pub")
    assert state["reads"] >= 2 and not (tmp_path / "pub").exists()


def test_symlink_swapped_in_after_scan_is_not_followed(tmp_path, monkeypatch):
    _, work, before = make_input(tmp_path)
    (work / "mod.txt").write_bytes(b"after")
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"SECRET")
    target = work / "mod.txt"

    def swap(path):
        if Path(path) == target:
            target.unlink()
            target.symlink_to(secret)

    monkeypatch.setattr(sr, "_before_copy", swap)
    with pytest.raises(ServerRuntimeError, match="unsafe_entry"):
        compute_result(before, work, tmp_path / "pub")
    assert not (tmp_path / "pub").exists()
    assert secret.read_bytes() == b"SECRET"


# --- RunResult через HttpSwarmdeckClient.run_result -------------------------------------------------

RUN = "00000000-0000-4000-8000-0000000000a1"
TASK = "00000000-0000-4000-8000-0000000000a2"
NODE = "00000000-0000-4000-8000-0000000000b2"
OWNER_UUID = "00000000-0000-4000-8000-0000000000c3"
OTHER = "00000000-0000-4000-8000-0000000000d4"
FILES = {"a.py": b"print(1)\n", "d/b.bin": b"\x00\x01\x02"}


def entries_for(files, mode=0o644):
    return [ManifestEntry(p, len(d), sha(d), mode) for p, d in sorted(files.items())]


def good_data(files=FILES, deleted=("old.txt",)):
    entries = entries_for(files)
    return {
        "run_id": RUN, "task_id": TASK, "server_id": NODE, "input_revision": "7", "input_digest": sha(b"in"),
        "result_digest": digest_of_bytes(canonical_bytes(entries)), "files_count": len(entries),
        "total_bytes": sum(e.size for e in entries), "files": [e.as_dict() for e in entries], "deleted": list(deleted),
        "download": {"version": 1, "node_id": NODE, "remote_path": f"results/{OWNER_UUID}/{NODE}/{RUN}/files"},
    }


@contextmanager
def owner_api(data, *, status=200, raw=None, seen=None):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if seen is not None:
                seen.append(self.path)
            body = raw if raw is not None else json.dumps({"schema_version": "0.2", "data": data}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield HttpSwarmdeckClient(f"http://127.0.0.1:{server.server_port}", allow_loopback_http_for_tests=True)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def fetch(data, **kw):
    with owner_api(data, **kw) as client:
        return client.run_result(RUN)


def test_run_result_good_envelope_is_parsed_into_typed_result():
    seen: list[str] = []
    data = good_data()
    with owner_api(data, seen=seen) as client:
        result = client.run_result(RUN.upper())
    assert seen == [f"/api/harness/runs/{RUN}/result"]
    assert isinstance(result, RunResult)
    assert (result.run_id, result.task_id, result.server_id, result.input_revision) == (RUN, TASK, NODE, "7")
    assert result.files == tuple(entries_for(FILES)) and result.deleted == ("old.txt",)
    assert (result.files_count, result.total_bytes) == (2, sum(len(d) for d in FILES.values()))
    assert result.remote_path == f"results/{OWNER_UUID}/{NODE}/{RUN}/files"
    assert result.result_digest == data["result_digest"] and result.input_digest == data["input_digest"]


def test_run_result_empty_result_is_valid():
    result = fetch(good_data({}, deleted=("x",)))
    assert result.files == () and result.deleted == ("x",) and result.result_digest == sha(b"[]")


def mutate(fn):
    data = good_data()
    fn(data)
    return data


BAD = {
    "tampered_digest": lambda d: d.update(result_digest="0" * 64),
    "digest_wrong_case": lambda d: d.update(result_digest=d["result_digest"].upper()),
    "tampered_file_sha": lambda d: d["files"][0].update(sha256="1" * 64),
    "tampered_file_size": lambda d: d["files"][0].update(size=d["files"][0]["size"] + 1),
    "bad_count": lambda d: d.update(files_count=5),
    "bad_total": lambda d: d.update(total_bytes=d["total_bytes"] + 1),
    "bool_count": lambda d: d.update(files_count=True),
    "negative_total": lambda d: d.update(total_bytes=-1),
    "remote_dotdot": lambda d: d["download"].update(remote_path=f"results/{OWNER_UUID}/{NODE}/../files"),
    "remote_traversal": lambda d: d["download"].update(remote_path=f"results/{OWNER_UUID}/{NODE}/{RUN}/files/../../x"),
    "remote_absolute": lambda d: d["download"].update(remote_path=f"/results/{OWNER_UUID}/{NODE}/{RUN}/files"),
    "remote_wrong_node": lambda d: d["download"].update(remote_path=f"results/{OWNER_UUID}/{OTHER}/{RUN}/files"),
    "remote_wrong_run": lambda d: d["download"].update(remote_path=f"results/{OWNER_UUID}/{NODE}/{OTHER}/files"),
    "remote_wrong_leaf": lambda d: d["download"].update(remote_path=f"results/{OWNER_UUID}/{NODE}/{RUN}/other"),
    "remote_trailing_slash": lambda d: d["download"].update(remote_path=f"results/{OWNER_UUID}/{NODE}/{RUN}/files/"),
    "remote_not_uuid": lambda d: d["download"].update(remote_path=f"results/x/{NODE}/{RUN}/files"),
    "download_node_mismatch": lambda d: d["download"].update(node_id=OTHER),
    "download_version": lambda d: d["download"].update(version=2),
    "download_extra_key": lambda d: d["download"].update(extra=1),
    "download_missing": lambda d: d.pop("download"),
    "run_id_mismatch": lambda d: d.update(run_id=OTHER),
    "task_not_uuid": lambda d: d.update(task_id="nope"),
    "server_upper": lambda d: d.update(server_id=NODE.upper()),
    "unknown_key": lambda d: d.update(surprise=1),
    "deleted_traversal": lambda d: d.update(deleted=["../etc/passwd"]),
    "deleted_absolute": lambda d: d.update(deleted=["/etc/passwd"]),
    "deleted_unsorted": lambda d: d.update(deleted=["b", "a"]),
    "deleted_duplicate": lambda d: d.update(deleted=["a", "a"]),
    "deleted_not_str": lambda d: d.update(deleted=[1]),
    "deleted_also_in_files": lambda d: d.update(deleted=["a.py"]),
    "file_path_traversal": lambda d: d["files"][0].update(path="../a.py"),
    "files_not_list": lambda d: d.update(files={}),
    "input_digest_bad": lambda d: d.update(input_digest="xyz"),
    "revision_empty": lambda d: d.update(input_revision=""),
    "mode_out_of_range": lambda d: d["files"][0].update(mode=0o7777),
}


@pytest.mark.parametrize("name", sorted(BAD))
def test_run_result_rejects_any_inconsistency_as_invalid_run_result(name):
    with pytest.raises(OwnerClientError) as info:
        fetch(mutate(BAD[name]))
    assert (info.value.status, info.value.code) == (200, "invalid_run_result")


def test_run_result_rejects_non_envelope_and_wrong_schema_and_non_dict_data():
    for raw in (b'{"schema_version":"0.1","data":null}', b'{"data":{}}'):
        with owner_api(None, raw=raw) as client, pytest.raises(OwnerClientError) as info:
            client.run_result(RUN)
        assert info.value.code == "invalid_run_result"
    with pytest.raises(OwnerClientError, match="Owner API"):
        fetch([1, 2])


def test_run_result_http_error_uses_existing_policy_and_bad_id_never_hits_network():
    seen: list[str] = []
    body = json.dumps({"schema_version": "0.2", "error": {"code": "run_not_found", "retryable": False}}).encode()
    with owner_api(None, status=404, raw=body, seen=seen) as client:
        with pytest.raises(OwnerClientError) as info:
            client.run_result(RUN)
        assert (info.value.status, info.value.code, info.value.outcome_unknown) == (404, "run_not_found", False)
        with pytest.raises(ValueError):
            client.run_result("not-a-uuid")
    assert len(seen) == 1


# --- download_run_result ------------------------------------------------------------------------------

LOCAL_OWNER = "owner-1"
FP_HOST = "203.0.113.7"


def transport_env(tmp_path):
    """Профиль сервера + закреплённый known_hosts + файл ключа (синтетические, как в test_verified_upload)."""
    blob = b"synthetic-host-key-blob-for-pinning"
    line = f"{FP_HOST} ssh-ed25519 " + base64.b64encode(blob).decode()
    fingerprint = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    key = tmp_path / "id_synthetic"
    key.write_text("synthetic\n")
    os.chmod(key, 0o600)
    work = tmp_path / "local-work"
    work.mkdir(exist_ok=True)
    profile = ServerProfile(owner_id=LOCAL_OWNER, server_id="srv-1", host=FP_HOST, user="worker", workspace="/srv/ws",
                            fingerprint=fingerprint, key_ref="k1", port=2222).with_node_id(NODE)
    cfg = Config(server=profile, workspace=WorkspaceConfig(str(work)), session=SessionConfig(str(tmp_path / "sessions")))
    return cfg, work, line, key


def run_result_for(files, deleted=("old.txt",)):
    return fetch(good_data(files, deleted))


def materializing_runner(files, calls, extra=None):
    """Детерминированная фикстура rsync: кладёт файлы в целевой каталог (последний аргумент argv)."""
    def runner(argv, **kw):
        calls.append(list(argv))
        target = Path(argv[-1].rstrip("/"))
        for rel, data in files.items():
            put(target, rel, data)
        if extra:
            extra(target)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
    return runner


def do_download(tmp_path, result, runner, staging="res-1"):
    cfg, work, line, key = transport_env(tmp_path)
    out = download_run_result(cfg, owner_id=LOCAL_OWNER, result=result, staging_id=staging,
                              key_resolver=lambda ref: key, known_hosts_lines=[line], runner=runner)
    return out, work


def test_download_run_result_verifies_real_bytes_and_surfaces_deletions(tmp_path):
    calls: list = []
    result = run_result_for(FILES)
    out, work = do_download(tmp_path, result, materializing_runner(FILES, calls))
    assert isinstance(out, RunResultDownload)
    assert (out.deleted, out.result_digest, out.run_id) == (("old.txt",), result.result_digest, RUN)
    staging = work / ".harness-staging" / "downloads" / "res-1"
    assert Path(out.download.local_staging_dir) == staging
    assert set(out.download.files) == set(FILES)
    assert (staging / "d" / "b.bin").read_bytes() == FILES["d/b.bin"]
    assert out.download.file_hashes == {p: sha(d) for p, d in FILES.items()}
    # источник — ровно каталог результата под workspace профиля; удалений локально не применялось
    assert len(calls) == 1
    assert calls[0][-2] == f"worker@{FP_HOST}:/srv/ws/results/{OWNER_UUID}/{NODE}/{RUN}/files/"
    assert out.download.source == calls[0][-2]
    assert not (work / "old.txt").exists()
    assert not list((work / ".harness-staging" / "incoming").iterdir())


def test_download_run_result_with_zero_files_creates_empty_verified_staging(tmp_path):
    calls: list = []
    result = run_result_for({}, deleted=("gone.txt", "sub/x"))
    out, work = do_download(tmp_path, result, materializing_runner({}, calls))
    staging = work / ".harness-staging" / "downloads" / "res-1"
    assert staging.is_dir() and list(staging.iterdir()) == []
    assert out.download.files == () and out.deleted == ("gone.txt", "sub/x")
    assert out.result_digest == sha(b"[]")


@pytest.mark.parametrize("mutation", ["content", "missing", "extra", "symlink", "size"])
def test_download_run_result_mismatch_is_transport_error_and_leaves_no_staging(tmp_path, mutation):
    served = dict(FILES)
    extra = None
    if mutation == "content":
        served["a.py"] = b"print(2)\n"  # тот же размер, другой хеш
    elif mutation == "size":
        served["a.py"] = b"print(1)\n\n"
    elif mutation == "missing":
        served.pop("d/b.bin")
    elif mutation == "extra":
        served["surprise.txt"] = b"x"
    else:
        extra = lambda target: (target / "link").symlink_to("/etc/hostname")  # noqa: E731
    result = run_result_for(FILES)
    with pytest.raises(TransportError):
        do_download(tmp_path, result, materializing_runner(served, [], extra))
    work = tmp_path / "local-work"
    assert not (work / ".harness-staging" / "downloads" / "res-1").exists()
    assert not list((work / ".harness-staging" / "incoming").iterdir())


def test_download_run_result_rejects_inconsistent_result_object_before_any_transfer(tmp_path):
    from dataclasses import replace
    calls: list = []
    good = run_result_for(FILES)
    forged = [
        replace(good, result_digest="0" * 64),
        replace(good, remote_path=f"results/{OWNER_UUID}/{NODE}/{OTHER}/files"),
        replace(good, remote_path="results/../../etc/files"),
        replace(good, remote_path="/etc"),
    ]
    for bad in forged:
        with pytest.raises(TransportError):
            do_download(tmp_path, bad, materializing_runner(FILES, calls))
    with pytest.raises(TransportError):
        do_download(tmp_path, {"not": "a RunResult"}, materializing_runner(FILES, calls))  # type: ignore[arg-type]
    assert calls == []


def test_download_run_result_failure_exit_and_existing_staging_are_errors(tmp_path):
    result = run_result_for(FILES)

    def failing(argv, **kw):
        return subprocess.CompletedProcess(argv, 23, stdout="", stderr="")

    with pytest.raises(TransportError, match="exited with code 23"):
        do_download(tmp_path, result, failing)
    work = tmp_path / "local-work"
    assert not (work / ".harness-staging" / "downloads" / "res-1").exists()
    # успех, затем повторное использование того же staging_id запрещено и ничего не перетирает
    do_download(tmp_path, result, materializing_runner(FILES, []))
    calls: list = []
    with pytest.raises(TransportError, match="already exists"):
        do_download(tmp_path, result, materializing_runner({"a.py": b"other"}, calls))
    assert calls == []
    assert (work / ".harness-staging" / "downloads" / "res-1" / "a.py").read_bytes() == FILES["a.py"]


def test_download_run_result_requires_server_profile(tmp_path):
    cfg = Config(workspace=WorkspaceConfig(str(tmp_path)), session=SessionConfig(str(tmp_path / "s")))
    with pytest.raises(TransportError, match="profile"):
        download_run_result(cfg, owner_id=LOCAL_OWNER, result=run_result_for(FILES), staging_id="x",
                            key_resolver=lambda r: "k", known_hosts_lines=[])
