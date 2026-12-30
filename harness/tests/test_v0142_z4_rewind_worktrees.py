"""Wave 2 Z4-REWIND-WORKTREES tests: merged /rewind, unmodified worktree cleanup, private GIT_INDEX_FILE & dead-end notes."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from sqwidix.port import ToolError
from sqwidix.rewind import (
    EditAndResendResult,
    RewindMode,
    SessionRewind,
    edit_and_resend,
    normalize_rewind_mode,
)
from sqwidix.session import (
    BOOKMARKS_FILE,
    CHECKPOINT_HISTORY,
    Session,
    SessionError,
    StateBookmark,
    fork_session_at_turn,
    list_bookmarks,
    list_user_turns,
    read_rewind_history,
    resolve_bookmark,
    save_bookmark,
    validate_bookmark_tag,
)
from sqwidix.snapshot import (
    DEAD_END_NOTES_FILE,
    SAFE_GIT_FLAGS,
    DeadEndNote,
    capture_git_tree_snapshot,
    format_dead_end_note,
    read_dead_end_notes,
    record_dead_end_note,
    restore_git_tree_snapshot,
)
from sqwidix.write_journal import WriteHook, WriteJournal
from sqwidix.zone_worktree import (
    ZoneWorktreeError,
    maybe_cleanup,
    maybeCleanup,
)

SID = "20261214-180000-z4test"


def _seed_multiturn_session(tmp_path: Path) -> tuple[Path, Path, str]:
    """Seed a session with 3 user turns and 3 journaled file writes."""
    ws = tmp_path / "work"
    ws.mkdir()
    base = tmp_path / "sessions"
    session = Session(base, SID).create()
    session.append_step({"agent": "root", "step": 0, "kind": "start", "goal": "turn 0"})

    messages: list[dict[str, str]] = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "first user prompt"},
    ]

    def checkpoint(phase: str, seq: int) -> None:
        session.write_checkpoint({
            "role": "root",
            "goal": "seed",
            "step": seq,
            "protocol_errors": 0,
            "messages": list(messages),
            "write_seq": seq,
            "last_checkpoint_reason": "write" if phase == "after_write" else phase,
        })

    hook = WriteHook(WriteJournal(base / SID), ws, checkpoint_cb=checkpoint)
    hook.execute_write("a.txt", b"v1\n", step=1)
    messages.append({"role": "assistant", "content": "wrote a.txt v1"})
    messages.append({"role": "user", "content": "second user prompt"})
    session.append_step({"agent": "root", "step": 1, "kind": "user", "content": "second user prompt"})

    hook.execute_write("b.txt", b"b1\n", step=2)
    messages.append({"role": "assistant", "content": "wrote b.txt b1"})
    messages.append({"role": "user", "content": "third user prompt"})
    session.append_step({"agent": "root", "step": 2, "kind": "user", "content": "third user prompt"})

    hook.execute_write("a.txt", b"v2\n", step=3)
    messages.append({"role": "assistant", "content": "wrote a.txt v2"})
    session.write_checkpoint({
        "role": "root",
        "goal": "seed",
        "step": 3,
        "protocol_errors": 0,
        "messages": list(messages),
        "write_seq": 3,
        "last_checkpoint_reason": "finish",
    })
    return ws, base, SID


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)

    def _git(*args: str) -> str:
        res = subprocess.run(
            ["git", *SAFE_GIT_FLAGS, *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
            check=True,
        )
        return res.stdout.strip()

    _git("init", "-b", "main")
    _git("config", "user.email", "z4@example.test")
    _git("config", "user.name", "Z4 Tester")
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    _git("add", "tracked.txt")
    _git("commit", "-m", "initial commit")
    return _git("rev-parse", "HEAD")


# ---- 1. MERGED /rewind (H08-S01-07 + H08-S03-10) ----


def test_rewind_mode_enum_and_normalization() -> None:
    assert RewindMode.CONVERSATION_AND_FILES.value == "conversation_and_files"
    assert RewindMode.CONVERSATION_ONLY.value == "conversation_only"
    assert RewindMode.FILES_ONLY.value == "files_only"

    assert normalize_rewind_mode(RewindMode.CONVERSATION_AND_FILES) is RewindMode.CONVERSATION_AND_FILES
    assert normalize_rewind_mode("conversation_and_files") is RewindMode.CONVERSATION_AND_FILES
    assert normalize_rewind_mode("both") is RewindMode.CONVERSATION_AND_FILES
    assert normalize_rewind_mode("conversation_only") is RewindMode.CONVERSATION_ONLY
    assert normalize_rewind_mode("task") is RewindMode.CONVERSATION_ONLY
    assert normalize_rewind_mode("files_only") is RewindMode.FILES_ONLY
    assert normalize_rewind_mode("files") is RewindMode.FILES_ONLY

    with pytest.raises(ToolError):
        normalize_rewind_mode("invalid_mode")


def test_session_rewind_three_explicit_modes_and_dead_end_note(tmp_path: Path) -> None:
    ws, base, sid = _seed_multiturn_session(tmp_path)
    sr = SessionRewind(base / sid, ws)

    # 1) conversation_only: forks conversation, leaves workspace files untouched
    res_conv = sr.restore(
        2,
        RewindMode.CONVERSATION_ONLY,
        dead_end_note=DeadEndNote("try regex parser", "fails on nested quotes"),
    )
    assert res_conv.mode == "conversation_only"
    assert res_conv.rewind_mode is RewindMode.CONVERSATION_ONLY
    assert res_conv.fork is not None
    assert (ws / "a.txt").read_text(encoding="utf-8") == "v2\n"
    assert res_conv.dead_end_note is not None
    assert "<dead-end-note" in res_conv.dead_end_note
    fork_cp = json.loads((base / res_conv.fork / "checkpoint.json").read_text(encoding="utf-8"))
    assert fork_cp["messages"][-1]["role"] == "system"
    assert "try regex parser" in fork_cp["messages"][-1]["content"]
    assert len(read_dead_end_notes(base / sid)) == 1

    # 2) conversation_and_files: restores files to seq=2 and creates a conversation fork
    res_both = sr.restore(2, RewindMode.CONVERSATION_AND_FILES)
    assert res_both.mode == "conversation_and_files"
    assert res_both.rewind_mode is RewindMode.CONVERSATION_AND_FILES
    assert res_both.fork is not None
    assert (ws / "a.txt").read_text(encoding="utf-8") == "v1\n"
    assert (ws / "b.txt").read_text(encoding="utf-8") == "b1\n"

    # 3) files_only: rewinds files to seq=1, does not create a conversation fork
    res_files = sr.restore(1, RewindMode.FILES_ONLY)
    assert res_files.mode == "files_only"
    assert res_files.rewind_mode is RewindMode.FILES_ONLY
    assert res_files.fork is None
    assert (ws / "a.txt").read_text(encoding="utf-8") == "v1\n"
    assert not (ws / "b.txt").exists()


def test_bookmarks_save_list_resolve_and_tag_validation(tmp_path: Path) -> None:
    ws, base, sid = _seed_multiturn_session(tmp_path)
    sdir = base / sid

    for bad_tag in ("", "   ", "../escape", "a/b", "has space", "-leading-dash", ".hidden", "a" * 65, "bad\x00tag"):
        with pytest.raises(ValueError):
            validate_bookmark_tag(bad_tag)
        with pytest.raises(ValueError):
            save_bookmark(sdir, bad_tag)

    bm1 = save_bookmark(sdir, "pre-refactor", write_seq=1, snapshot_ref="tree:abc1234", note="clean baseline")
    bm2 = save_bookmark(sdir, "checkpoint_v2.0", write_seq=2, snapshot_ref="tree:def5678")
    assert isinstance(bm1, StateBookmark)
    assert (sdir / BOOKMARKS_FILE).stat().st_mode & 0o777 == 0o600

    # Updating an existing tag supersedes the previous entry in list/resolve
    bm1_updated = save_bookmark(sdir, "pre-refactor", write_seq=2, snapshot_ref="tree:9999999")
    listed = list_bookmarks(sdir)
    assert [b.tag for b in listed] == ["checkpoint_v2.0", "pre-refactor"]
    resolved = resolve_bookmark(sdir, "pre-refactor")
    assert resolved == bm1_updated
    assert resolved is not None and resolved.snapshot_ref == "tree:9999999"
    assert resolve_bookmark(sdir, "does-not-exist") is None
    assert bm2.write_seq == 2

    # SessionRewind.restore_bookmark uses the resolved bookmark's write_seq
    sr = SessionRewind(sdir, ws)
    restored = sr.restore_bookmark("pre-refactor", RewindMode.FILES_ONLY)
    assert restored.write_seq == 2
    assert (ws / "a.txt").read_text(encoding="utf-8") == "v1\n"
    assert (ws / "b.txt").read_text(encoding="utf-8") == "b1\n"


def test_list_user_turns_and_fork_session_at_turn_preserves_parent(tmp_path: Path) -> None:
    ws, base, sid = _seed_multiturn_session(tmp_path)
    sdir = base / sid

    turns = list_user_turns(sdir)
    assert len(turns) == 3
    assert [t.content for t in turns] == [
        "first user prompt",
        "second user prompt",
        "third user prompt",
    ]
    assert [t.turn_index for t in turns] == [0, 1, 2]
    assert turns[0].write_seq == 1
    assert turns[1].write_seq == 2
    assert turns[2].write_seq == 3

    parent_cp_before = (sdir / "checkpoint.json").read_bytes()
    parent_journal_before = (sdir / "session.jsonl").read_bytes()

    child_id = fork_session_at_turn(sdir, 1, include_turn=True)
    child_dir = base / child_id
    assert child_dir.is_dir()

    # Parent session must be completely untouched
    assert (sdir / "checkpoint.json").read_bytes() == parent_cp_before
    assert (sdir / "session.jsonl").read_bytes() == parent_journal_before

    child_cp = json.loads((child_dir / "checkpoint.json").read_text(encoding="utf-8"))
    assert child_cp["forked_from"] == sid
    assert child_cp["fork_turn_index"] == 1
    assert child_cp["messages"][-1] == {"role": "user", "content": "second user prompt"}
    assert len(child_cp["messages"]) == 4  # system, user0, assistant0, user1

    child_excl_id = fork_session_at_turn(sdir, 1, new_session_id="custom-fork-excl", include_turn=False)
    assert child_excl_id == "custom-fork-excl"
    excl_cp = json.loads((base / child_excl_id / "checkpoint.json").read_text(encoding="utf-8"))
    assert len(excl_cp["messages"]) == 3  # stops right before user1

    with pytest.raises(ValueError):
        fork_session_at_turn(sdir, 99)
    with pytest.raises(SessionError):
        fork_session_at_turn(sdir, 1, new_session_id="custom-fork-excl")


def test_edit_and_resend_atomic_success_and_conflict_abort(tmp_path: Path) -> None:
    ws, base, sid = _seed_multiturn_session(tmp_path)
    sdir = base / sid

    # Introduce an external conflict on a.txt -> atomic edit_and_resend must abort BEFORE touching checkpoint.json
    (ws / "a.txt").write_text("external user edit\n", encoding="utf-8")
    cp_before = (sdir / "checkpoint.json").read_bytes()

    with pytest.raises(ToolError, match="conflicts"):
        edit_and_resend(
            sdir,
            ws,
            1,
            "revised second prompt",
            mode=RewindMode.CONVERSATION_AND_FILES,
        )
    # Checkpoint was NOT mutated and external edit was NOT overwritten
    assert (sdir / "checkpoint.json").read_bytes() == cp_before
    assert (ws / "a.txt").read_text(encoding="utf-8") == "external user edit\n"

    # Restore external edit so workspace matches journal tip, then perform atomic edit_and_resend
    (ws / "a.txt").write_text("v2\n", encoding="utf-8")
    result = edit_and_resend(
        sdir,
        ws,
        1,
        "revised second prompt",
        mode=RewindMode.CONVERSATION_AND_FILES,
        dead_end_note=DeadEndNote("rewrite a.txt to v2", "broke integration test"),
    )
    assert isinstance(result, EditAndResendResult)
    assert result.previous_content == "second user prompt"
    assert result.new_content == "revised second prompt"
    assert result.write_seq == 2
    assert (ws / "a.txt").read_text(encoding="utf-8") == "v1\n"
    assert (ws / "b.txt").read_text(encoding="utf-8") == "b1\n"

    updated_cp = json.loads((sdir / "checkpoint.json").read_text(encoding="utf-8"))
    assert updated_cp["messages"][-1] == {"role": "user", "content": "revised second prompt"}
    assert updated_cp["messages"][-2]["role"] == "system"
    assert "<dead-end-note" in updated_cp["messages"][-2]["content"]
    assert "broke integration test" in updated_cp["messages"][-2]["content"]


# ---- 2. H08-S01-08: Automatic cleanup of unmodified worktrees ----


def test_maybe_cleanup_removes_unmodified_worktree_and_preserves_modified(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_git_repo(repo)
    wt_root = tmp_path / "worktrees"
    wt_root.mkdir()

    def _add_wt(name: str) -> tuple[Path, str]:
        wt = wt_root / name
        branch = f"zones/run1/{name}"
        subprocess.run(
            ["git", *SAFE_GIT_FLAGS, "worktree", "add", "-b", branch, str(wt), base_sha],
            cwd=str(repo),
            check=True,
            capture_output=True,
            text=True,
        )
        return wt, branch

    # 1) Unmodified worktree (using short SHA) -> dry_run first, then removed cleanly
    wt_clean, branch_clean = _add_wt("z-clean")
    dry = maybe_cleanup(wt_clean, base_sha[:12], repo_root=repo, dry_run=True)
    assert dry.cleaned is False
    assert dry.reason == "unmodified_dry_run"
    assert wt_clean.is_dir()

    cleaned = maybeCleanup(wt_clean, base_sha[:12], repo_root=repo)
    assert cleaned.cleaned is True
    assert cleaned.reason == "unmodified_removed"
    assert cleaned.branch_deleted is True
    assert not wt_clean.exists()
    branch_check = subprocess.run(
        ["git", *SAFE_GIT_FLAGS, "branch", "--list", branch_clean],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    assert branch_check.stdout.strip() == ""

    # 2) Worktree with untracked file -> preserved
    wt_untracked, _ = _add_wt("z-untracked")
    (wt_untracked / "scratch.txt").write_text("untracked\n", encoding="utf-8")
    res_untracked = maybe_cleanup(wt_untracked, base_sha, repo_root=repo)
    assert res_untracked.cleaned is False
    assert res_untracked.has_untracked_files is True
    assert "untracked_files" in res_untracked.reason
    assert wt_untracked.is_dir()

    # 3) Worktree with unstaged tracked edit -> preserved
    wt_dirty, _ = _add_wt("z-dirty")
    (wt_dirty / "tracked.txt").write_text("modified\n", encoding="utf-8")
    res_dirty = maybe_cleanup(wt_dirty, base_sha, repo_root=repo)
    assert res_dirty.cleaned is False
    assert res_dirty.has_tracked_changes is True
    assert "tracked_changes" in res_dirty.reason
    assert wt_dirty.is_dir()

    # 4) Worktree with staged edit -> preserved
    wt_staged, _ = _add_wt("z-staged")
    (wt_staged / "tracked.txt").write_text("staged\n", encoding="utf-8")
    subprocess.run(["git", *SAFE_GIT_FLAGS, "add", "tracked.txt"], cwd=str(wt_staged), check=True)
    res_staged = maybe_cleanup(wt_staged, base_sha, repo_root=repo)
    assert res_staged.cleaned is False
    assert res_staged.has_tracked_changes is True
    assert wt_staged.is_dir()

    # 5) Worktree with a commit ahead of base_sha -> preserved
    wt_commit, _ = _add_wt("z-commit")
    (wt_commit / "tracked.txt").write_text("committed\n", encoding="utf-8")
    subprocess.run(["git", *SAFE_GIT_FLAGS, "commit", "-am", "zone work"], cwd=str(wt_commit), check=True)
    res_commit = maybe_cleanup(wt_commit, base_sha, repo_root=repo)
    assert res_commit.cleaned is False
    assert res_commit.has_commits is True
    assert "commits_ahead" in res_commit.reason
    assert wt_commit.is_dir()

    # 6) Missing worktree & invalid base_sha
    res_missing = maybe_cleanup(wt_root / "nonexistent", base_sha, repo_root=repo)
    assert res_missing.cleaned is False
    assert res_missing.reason == "worktree_missing"

    with pytest.raises(ZoneWorktreeError):
        maybe_cleanup(wt_commit, "not-a-sha")


# ---- 3. H08-S10-10: Private GIT_INDEX_FILE snapshots & <dead-end-note> ----


def test_git_tree_snapshot_preserves_user_index_and_uses_safe_flags(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    # User stages a deliberate change in .git/index AND has an unstaged + untracked file
    (repo / "tracked.txt").write_text("user staged version\n", encoding="utf-8")
    subprocess.run(["git", *SAFE_GIT_FLAGS, "add", "tracked.txt"], cwd=str(repo), check=True)
    (repo / "tracked.txt").write_text("working tree version\n", encoding="utf-8")
    (repo / "extra.txt").write_text("untracked at snap\n", encoding="utf-8")

    real_index = repo / ".git" / "index"
    index_bytes_before = real_index.read_bytes()
    staged_diff_before = subprocess.run(
        ["git", *SAFE_GIT_FLAGS, "diff", "--cached"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    seen_cmds: list[list[str]] = []
    seen_index_paths: list[str] = []

    def spy_runner(cmd, **kwargs):
        seen_cmds.append(list(cmd))
        env = kwargs.get("env") or {}
        if "GIT_INDEX_FILE" in env:
            seen_index_paths.append(env["GIT_INDEX_FILE"])
        return subprocess.run(cmd, **kwargs)

    snap = capture_git_tree_snapshot(repo, include_untracked=True, runner=spy_runner)
    assert len(snap.tree_sha) == 40
    assert snap.index_file_mode == 0o600
    assert seen_cmds and all(cmd[1:5] == list(SAFE_GIT_FLAGS) for cmd in seen_cmds)
    assert seen_index_paths
    for idx_path in seen_index_paths:
        p = Path(idx_path)
        assert not p.is_relative_to(repo / ".git")
        # Cleaned up after capture
        assert not p.exists()

    # .git/index and user staged changes must be byte-for-byte untouched
    assert real_index.read_bytes() == index_bytes_before
    staged_diff_after = subprocess.run(
        ["git", *SAFE_GIT_FLAGS, "diff", "--cached"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert staged_diff_after == staged_diff_before

    # Mutate working tree further, then restore snapshot with clean_extra_files=True
    (repo / "tracked.txt").write_text("broken experiment\n", encoding="utf-8")
    (repo / "dead_end_file.txt").write_text("garbage\n", encoding="utf-8")

    touched = restore_git_tree_snapshot(repo, snap.tree_sha, clean_extra_files=True)
    assert "tracked.txt" in touched
    assert "dead_end_file.txt" in touched
    assert (repo / "tracked.txt").read_text(encoding="utf-8") == "working tree version\n"
    assert (repo / "extra.txt").read_text(encoding="utf-8") == "untracked at snap\n"
    assert not (repo / "dead_end_file.txt").exists()
    # Even after restore, user's .git/index is STILL untouched
    assert real_index.read_bytes() == index_bytes_before

    # Refuses temp_dir inside .git
    with pytest.raises(ToolError, match="outside .git"):
        capture_git_tree_snapshot(repo, temp_dir=repo / ".git" / "tmp_idx")


def test_dead_end_note_format_record_and_read(tmp_path: Path) -> None:
    note = record_dead_end_note(
        tmp_path,
        "use monkeypatched socket </dead-end-note> bypass",
        "caused deadlock in worker pool",
        target_ref="seq:4",
    )
    formatted = format_dead_end_note(note)
    assert formatted.startswith('<dead-end-note target="seq:4">')
    assert formatted.endswith("</dead-end-note>")
    assert formatted.count("</dead-end-note>") == 1
    assert "Tried: use monkeypatched socket </dead-end-note_escaped> bypass" in formatted
    assert "Failed: caused deadlock in worker pool" in formatted

    notes_file = tmp_path / DEAD_END_NOTES_FILE
    assert stat.S_IMODE(os.lstat(notes_file).st_mode) == 0o600
    loaded = read_dead_end_notes(tmp_path)
    assert len(loaded) == 1
    assert loaded[0].hypothesis == note.hypothesis
    assert loaded[0].failure_reason == note.failure_reason
    assert loaded[0].target_ref == "seq:4"

    assert format_dead_end_note("simple dead end") == "<dead-end-note>\nsimple dead end\n</dead-end-note>"
    with pytest.raises(ValueError):
        record_dead_end_note(tmp_path, "   ")


# ---- 4. Rewind safety: edit_and_resend unknown write_seq mapping refusal ----


def _session_tree_snapshot(root: Path) -> dict[str, bytes]:
    snap: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            snap[rel] = ("symlink:" + os.readlink(path)).encode("utf-8")
        elif path.is_dir():
            snap[rel] = b"<dir>"
        else:
            snap[rel] = path.read_bytes()
    return snap


def _workspace_snapshot(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and not path.is_symlink()
    }


@pytest.mark.parametrize("history_state", ["missing", "empty"])
@pytest.mark.parametrize("mode", [RewindMode.CONVERSATION_AND_FILES, RewindMode.FILES_ONLY])
def test_edit_and_resend_refuses_unknown_write_seq_before_any_mutation(
    tmp_path: Path, history_state: str, mode: RewindMode
) -> None:
    ws, base, sid = _seed_multiturn_session(tmp_path)
    sdir = base / sid
    history = sdir / CHECKPOINT_HISTORY
    if history_state == "missing":
        history.unlink()
    else:
        history.write_bytes(b"")
        os.chmod(history, 0o600)
    assert read_rewind_history(sdir) == []
    turns = list_user_turns(sdir)
    assert len(turns) == 3
    assert all(turn.write_seq is None for turn in turns)

    ws_before = _workspace_snapshot(ws)
    session_before = _session_tree_snapshot(sdir)
    assert ws_before == {"a.txt": b"v2\n", "b.txt": b"b1\n"}

    with pytest.raises(ToolError, match="no reliable write_seq mapping"):
        edit_and_resend(sdir, ws, 1, "revised second prompt", mode=mode)

    assert _workspace_snapshot(ws) == ws_before
    assert _session_tree_snapshot(sdir) == session_before
    assert (ws / "a.txt").read_text(encoding="utf-8") == "v2\n"
    assert (ws / "b.txt").read_text(encoding="utf-8") == "b1\n"


def test_edit_and_resend_unknown_write_seq_refuses_before_note_or_snapshot(tmp_path: Path) -> None:
    ws, base, sid = _seed_multiturn_session(tmp_path)
    sdir = base / sid
    (sdir / CHECKPOINT_HISTORY).unlink()
    assert all(turn.write_seq is None for turn in list_user_turns(sdir))
    ws_before = _workspace_snapshot(ws)
    session_before = _session_tree_snapshot(sdir)
    called: list[str] = []

    with pytest.raises(ToolError, match="no reliable write_seq mapping"):
        edit_and_resend(
            sdir,
            ws,
            1,
            "revised second prompt",
            dead_end_note=DeadEndNote("hypothesis", "reason"),
            snapshot_restore_fn=lambda: called.append("snapshot"),
        )

    assert called == []
    assert _workspace_snapshot(ws) == ws_before
    assert _session_tree_snapshot(sdir) == session_before
    assert not (sdir / DEAD_END_NOTES_FILE).exists()


def test_edit_and_resend_conversation_only_without_history_mapping_still_works(tmp_path: Path) -> None:
    ws, base, sid = _seed_multiturn_session(tmp_path)
    sdir = base / sid
    (sdir / CHECKPOINT_HISTORY).unlink()
    assert all(turn.write_seq is None for turn in list_user_turns(sdir))
    ws_before = _workspace_snapshot(ws)

    result = edit_and_resend(sdir, ws, 1, "revised second prompt", mode=RewindMode.CONVERSATION_ONLY)

    assert result.previous_content == "second user prompt"
    assert result.new_content == "revised second prompt"
    assert result.rewind_mode is RewindMode.CONVERSATION_ONLY
    assert _workspace_snapshot(ws) == ws_before
    updated_cp = json.loads((sdir / "checkpoint.json").read_text(encoding="utf-8"))
    assert updated_cp["messages"][-1] == {"role": "user", "content": "revised second prompt"}


def test_edit_and_resend_explicit_initial_write_seq_zero_still_rolls_back(tmp_path: Path) -> None:
    ws = tmp_path / "work"
    ws.mkdir()
    base = tmp_path / "sessions"
    session = Session(base, SID).create()
    session.append_step({"agent": "root", "step": 0, "kind": "start", "goal": "seed"})
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "first user prompt"},
        {"role": "assistant", "content": "reply"},
        {"role": "user", "content": "second user prompt"},
    ]

    def checkpoint(phase: str, seq: int) -> None:
        session.write_checkpoint({
            "role": "root",
            "goal": "seed",
            "step": seq,
            "protocol_errors": 0,
            "messages": list(messages),
            "write_seq": seq,
            "last_checkpoint_reason": "write" if phase == "after_write" else phase,
        })

    hook = WriteHook(WriteJournal(base / SID), ws, checkpoint_cb=checkpoint)
    hook.execute_write("a.txt", b"v1\n", step=1)
    sdir = base / SID
    assert [turn.write_seq for turn in list_user_turns(sdir)] == [0, 1]

    result = edit_and_resend(
        sdir, ws, 0, "rewritten first prompt", mode=RewindMode.CONVERSATION_AND_FILES
    )

    assert result.write_seq == 0
    assert result.deleted == ("a.txt",)
    assert result.previous_content == "first user prompt"
    assert not (ws / "a.txt").exists()
    updated_cp = json.loads((sdir / "checkpoint.json").read_text(encoding="utf-8"))
    assert updated_cp["write_seq"] == 0
    assert updated_cp["messages"] == [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "rewritten first prompt"},
    ]
