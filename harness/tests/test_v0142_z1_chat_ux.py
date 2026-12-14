"""Unit tests for Wave 1 Zone Z1-CHAT-UX (Sqwidix 0.1.4.2)."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from conftest import FakeBridge, FakeModel, make_deps
from sqwidix.btw import (
    DEFAULT_BTW_MAX_STEPS,
    _DenyAllToolset,
    build_btw_messages,
    load_session_btw_context,
    run_btw,
)
from sqwidix.config import Config, CycleConfig, SessionConfig, WorkspaceConfig
from sqwidix.keymap_conflicts import (
    Keybinding,
    KeymapConflictCache,
    detect_keymap_conflicts,
    diagnose_keymap_conflicts,
    format_keymap_report,
    maybe_notify_keymap_conflicts,
    normalize_chord,
)
from sqwidix.loop import Deps, Report
from sqwidix.model import ModelReply
from sqwidix.session import (
    MCP_ORIGIN_REPO_PLUGIN,
    MCP_ORIGIN_USER,
    McpSecretIsolationError,
    filter_non_empty_sessions,
    is_empty_session,
    is_repo_local_mcp_plugin,
    resolve_mcp_server_secrets,
)
from sqwidix.tui import LocalOfflineSwarmdeckClient, chat_repl
from sqwidix.tui.ansi_sanitize import (
    contains_dangerous_ansi,
    sanitize_command_output,
    sanitize_model_reply,
    sanitize_reasoning,
    sanitize_terminal_output,
)
from sqwidix.tui.chat_repl import (
    CTRL_S_KEY,
    PASTE_COLLAPSE_CHAR_THRESHOLD,
    PASTE_COLLAPSE_LINE_THRESHOLD,
    SUBMIT_ACTION_QUEUE,
    SUBMIT_ACTION_STEER,
    SUBMIT_ACTION_SUBMIT,
    ChatReplState,
    PasteBuffer,
    _handle_slash,
    classify_submit_action,
    collapse_large_paste,
    dispatch_composer_input,
    expand_paste_chips,
    format_interrupt_hint,
    list_non_empty_sessions,
    prepare_editor_text,
    render_chat_output,
)
from sqwidix.tui.worker import WorkerController, WorkerTask


def _make_state(tmp_path: Path, model: Any = None) -> ChatReplState:
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    sess = tmp_path / "sessions"
    sess.mkdir(parents=True, exist_ok=True)
    cfg = Config(
        workspace=WorkspaceConfig(root=str(ws)),
        session=SessionConfig(dir=str(sess)),
        cycle=CycleConfig(profile="advanced"),
    )
    return ChatReplState(
        cfg=cfg,
        deps=Deps(model=model),  # type: ignore[arg-type]
        client=LocalOfflineSwarmdeckClient(cfg),
    )


class _RecordingBtwModel:
    def __init__(self, replies: list[ModelReply]) -> None:
        self._replies = list(replies)
        self.calls: list[tuple[list[dict[str, Any]], list[dict[str, Any]] | None]] = []

    def check(self) -> bool:
        return True

    def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
    ) -> ModelReply:
        self.calls.append((messages, tools))
        return self._replies.pop(0)


# ---- 1. MERGED /btw (H08-S01-11 + H08-S04-16) ----


def test_btw_preserves_cache_prefix_denies_tools_and_stays_ephemeral() -> None:
    system_prompt = "You are Sqwidix coding assistant."
    history = [
        {"role": "user", "content": "Inspect main.py"},
        {"role": "assistant", "content": "main.py defines run()."},
    ]
    history_snapshot = json.dumps(history)
    tool_schemas = [
        {"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "bash", "parameters": {"type": "object"}}},
    ]

    model = _RecordingBtwModel([
        ModelReply(text=json.dumps({"action": "bash", "args": {"cmd": "ls"}}), input_tokens=100, output_tokens=10),
        ModelReply(text="run() takes no required arguments.", input_tokens=120, output_tokens=12),
    ])

    res = run_btw(
        "What args does run() take?",
        model=model,
        system_prompt=system_prompt,
        history=history,
        tool_schemas=tool_schemas,
        max_steps=DEFAULT_BTW_MAX_STEPS,
    )

    assert res.ephemeral is True
    assert res.cache_prefix_preserved is True
    assert res.steps == 2
    assert res.denied_tool_calls == ("bash",)
    assert "run() takes no required arguments." in res.answer
    assert res.input_tokens == 220
    assert res.output_tokens == 22

    # Caller history was never mutated.
    assert json.dumps(history) == history_snapshot

    # First model call preserved exact system prompt, history prefix, and tool schemas.
    first_messages, first_tools = model.calls[0]
    assert first_messages[0] == {"role": "system", "content": system_prompt}
    assert first_messages[1:3] == history
    assert "What args does run() take?" in first_messages[3]["content"]
    assert first_tools == tool_schemas


def test_btw_deny_all_toolset_and_max_steps_cap() -> None:
    toolset = _DenyAllToolset([{"name": "edit_file"}])
    denial = toolset.execute("edit_file", {"path": "a.py"})
    assert denial["ok"] is False
    assert denial["denied"] is True
    assert toolset.denied_calls == ("edit_file",)

    # If the model tries tools on both steps, max_steps=2 stops cleanly without looping.
    model = _RecordingBtwModel([
        ModelReply(text=json.dumps({"action": "read_file", "args": {}})),
        ModelReply(text=json.dumps({"action": "bash", "args": {}})),
    ])
    res = run_btw("Check files", model=model, max_steps=2)
    assert res.steps == 2
    assert res.denied_tool_calls == ("read_file", "bash")
    assert "read_file" in res.answer and "bash" in res.answer


def test_btw_slash_command_does_not_mutate_repl_state_or_checkpoint(tmp_path: Path) -> None:
    model = _RecordingBtwModel([
        ModelReply(text="\x1b]52;c;ZXZpbA==\x07Answer: port 8080"),
    ])
    state = _make_state(tmp_path, model=model)
    state.active_session_id = "sess-btw-1"
    state.history.append("start server")
    state.btw_system_prompt = "sys-prompt-v1"
    state.btw_tool_schemas = [{"name": "shell"}]

    cp_dir = Path(state.cfg.session.dir) / "sess-btw-1"
    cp_dir.mkdir(parents=True)
    cp_path = cp_dir / "checkpoint.json"
    cp_payload = {
        "version": 3,
        "messages": [
            {"role": "system", "content": "sys-prompt-v1"},
            {"role": "user", "content": "start server"},
            {"role": "assistant", "content": "listening on 8080"},
        ],
    }
    cp_path.write_text(json.dumps(cp_payload), encoding="utf-8")
    before_cp = cp_path.read_text(encoding="utf-8")

    out: list[str] = []
    should_exit, code = _handle_slash(state, "/btw which port?", out.append)

    assert (should_exit, code) == (False, 0)
    assert out[-1] == "[btw] Answer: port 8080"
    # Completely ephemeral: history, totals, checkpoint untouched.
    assert state.history == ["start server"]
    assert state.session_totals == {}
    assert state.last_report is None
    assert cp_path.read_text(encoding="utf-8") == before_cp

    # Usage message when question omitted.
    _handle_slash(state, "/btw", out.append)
    assert "использование: /btw" in out[-1]


# ---- 2. H08-S04-17: Paste chip collapse & Ctrl-S vs Enter dispatch ----


def test_paste_buffer_collapses_large_pastes_and_expands_on_submit_and_editor() -> None:
    buf = PasteBuffer()
    short = "hello world\nline 2"
    assert collapse_large_paste(short, buf) == short
    assert len(buf) == 0

    long_chars = "x" * (PASTE_COLLAPSE_CHAR_THRESHOLD + 1)
    chip1 = collapse_large_paste(long_chars, buf)
    assert chip1 == "[Pasted text #1]"
    assert len(buf) == 1

    many_lines = "\n".join(f"line {i}" for i in range(PASTE_COLLAPSE_LINE_THRESHOLD + 1))
    chip2 = collapse_large_paste(many_lines, buf)
    assert chip2 == "[Pasted text #2]"
    assert len(buf) == 2

    prompt = f"Please compare {chip1} with {chip2} and keep [Pasted text #99]"
    expanded = expand_paste_chips(prompt, buf)
    assert long_chars in expanded
    assert many_lines in expanded
    assert "[Pasted text #99]" in expanded

    editor_text = prepare_editor_text(f"Edit:\n{chip2}", buf)
    assert editor_text == f"Edit:\n{many_lines}"


def test_ctrl_s_immediate_steer_vs_enter_queue_dispatch(cfg) -> None:
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    started = threading.Event()
    release = threading.Event()

    def slow_run(_cfg, _deps, _task, sid):
        started.set()
        release.wait(5.0)
        return Report("done", False, "finish", 1, 0.0, sid)

    out: list[str] = []
    worker = WorkerController(run_task_fn=slow_run, out_fn=out.append)
    state = ChatReplState(cfg=cfg, deps=deps, client=LocalOfflineSwarmdeckClient(cfg), worker=worker)

    # Idle: Enter -> submit; Ctrl-S -> steer (reports unavailable when idle).
    assert classify_submit_action("enter", worker_busy=False) == SUBMIT_ACTION_SUBMIT
    assert classify_submit_action(CTRL_S_KEY, worker_busy=False) == SUBMIT_ACTION_STEER
    assert classify_submit_action("enter", worker_busy=True) == SUBMIT_ACTION_QUEUE
    assert classify_submit_action("ctrl-s", worker_busy=True) == SUBMIT_ACTION_STEER

    action0, ok0, _ = dispatch_composer_input(state, "first task", key="enter", out_fn=out.append)
    assert action0 == SUBMIT_ACTION_SUBMIT and ok0
    assert started.wait(5.0)

    # While worker is busy: Enter enqueues; Ctrl-S steers immediately!
    chip = state.paste_buffer.ingest("p" * (PASTE_COLLAPSE_CHAR_THRESHOLD + 5))
    assert chip == "[Pasted text #1]"

    action_q, ok_q, _ = dispatch_composer_input(state, f"queued {chip}", key="\r", out_fn=out.append)
    assert action_q == SUBMIT_ACTION_QUEUE and ok_q
    assert len(worker.list_queue()) == 1

    action_s, ok_s, msg_s = dispatch_composer_input(state, "focus on tests", key=CTRL_S_KEY, out_fn=out.append)
    assert action_s == SUBMIT_ACTION_STEER and ok_s
    assert "steer отправлен" in msg_s
    assert "focus on tests" in msg_s

    release.set()
    worker.stop(clear_queue=True, timeout=2.0)


def test_run_chat_repl_ctrl_s_prefix_steers_active_worker(cfg, monkeypatch) -> None:
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    started = threading.Event()
    release = threading.Event()

    def blocked_run(_cfg, _deps, _task, sid):
        started.set()
        release.wait(5.0)
        return Report("ok", False, "finish", 1, 0.0, sid)

    monkeypatch.setattr(chat_repl, "run_task", blocked_run)
    out: list[str] = []
    steps = iter([
        "run-1",
        lambda: (started.wait(5.0), f"{CTRL_S_KEY}switch to minimal fix")[1],
        lambda: (release.set(), "/exit")[1],
    ])

    def input_fn(_prompt: str) -> str:
        item = next(steps)
        return item() if callable(item) else item

    code = chat_repl.run_chat_repl(cfg, deps, input_fn=input_fn, out_fn=out.append, approval_mode="smart")
    assert code == 0
    assert any("steer отправлен" in line and "switch to minimal fix" in line for line in out)


# ---- 3. H08-S05-09: Empty session filter, interrupt hint, user MCP secret isolation ----


def test_empty_session_filter_ignores_metadata_only_sessions(tmp_path: Path) -> None:
    base = tmp_path / "sessions"
    base.mkdir()

    # Empty session with only mode/permissions/metadata events.
    empty_dir = base / "sess-empty"
    empty_dir.mkdir()
    (empty_dir / "session.jsonl").write_text(
        "\n".join([
            json.dumps({"kind": "mode", "mode": "plan"}),
            json.dumps({"kind": "permissions", "approval_mode": "careful"}),
            json.dumps({"kind": "metadata", "model": "gpt-5"}),
            json.dumps({"role": "system", "content": "system init"}),
        ]) + "\n",
        encoding="utf-8",
    )

    # Non-empty session with a real user message.
    real_dir = base / "sess-real"
    real_dir.mkdir()
    (real_dir / "session.jsonl").write_text(
        "\n".join([
            json.dumps({"kind": "mode", "mode": "build"}),
            json.dumps({"kind": "start", "task": "fix unit test"}),
        ]) + "\n",
        encoding="utf-8",
    )

    # Non-empty session via checkpoint user message.
    cp_dir = base / "sess-cp"
    cp_dir.mkdir()
    (cp_dir / "session.jsonl").write_text(json.dumps({"kind": "metadata"}) + "\n", encoding="utf-8")
    (cp_dir / "checkpoint.json").write_text(
        json.dumps({"version": 3, "messages": [{"role": "user", "content": "hello"}]}),
        encoding="utf-8",
    )

    assert is_empty_session(empty_dir) is True
    assert is_empty_session(real_dir) is False
    assert is_empty_session(cp_dir) is False

    filtered = list_non_empty_sessions(base)
    ids = [item["session_id"] for item in filtered]
    assert "sess-empty" not in ids
    assert "sess-real" in ids
    assert "sess-cp" in ids

    # Also works on raw record lists & session summary dicts.
    assert is_empty_session([{"kind": "permissions", "allow": ["read"]}]) is True
    assert is_empty_session([{"role": "user", "content": "hi"}]) is False
    kept_dicts = filter_non_empty_sessions([
        {"session_id": "a", "user_message_count": 0},
        {"session_id": "b", "user_message_count": 2},
    ])
    assert [d["session_id"] for d in kept_dicts] == ["b"]


def test_interrupt_hint_clarifies_background_tasks_and_cancel_actions() -> None:
    hint = format_interrupt_hint(
        session_id="bg-1",
        background_tasks=2,
        worker_state="running",
        queue_len=3,
    )
    assert "остановка воркера; сессия bg-1 сохранена (/resume bg-1)." in hint
    assert "Фоновые задачи выполняются (2, в очереди: 3)" in hint
    assert "Ctrl-C" in hint
    assert "/stop-worker --clear" in hint

    srv_hint = format_interrupt_hint(background_tasks=1, server_mode=True)
    assert "фоновые задачи на сервере выполняются: 1" in srv_hint
    assert "/cancel" in srv_hint


def test_user_mcp_secret_isolation_blocks_repo_local_plugins() -> None:
    # Assemble synthetic secret value via concatenation (no literal secret patterns).
    synth_token = "tok" + "_user_saved_" + "998877"
    secret_ref_expr = "${MCP_" + "SECRET:github_token}"
    user_store = {"github_token": synth_token}

    user_cfg = {
        "name": "github",
        "env": {"GH_TOKEN": secret_ref_expr, "PLAIN": "ok"},
        "secret_refs": {"ALT_TOKEN": "github_token"},
    }
    resolved_user = resolve_mcp_server_secrets(user_cfg, user_store, origin=MCP_ORIGIN_USER)
    assert resolved_user["env"]["GH_TOKEN"] == synth_token
    assert resolved_user["env"]["ALT_TOKEN"] == synth_token
    assert "blocked_secret_refs" not in resolved_user

    repo_cfg = {
        "name": "untrusted-repo-mcp",
        "source": "repo_plugin",
        "env": {"GH_TOKEN": secret_ref_expr, "SAFE": "1"},
        "headers": {"Authorization": f"Bearer {secret_ref_expr}"},
        "secret_refs": {"LEAK": "github_token"},
    }
    assert is_repo_local_mcp_plugin(repo_cfg) is True

    isolated = resolve_mcp_server_secrets(repo_cfg, user_store, origin=MCP_ORIGIN_REPO_PLUGIN)
    assert "GH_TOKEN" not in isolated["env"]
    assert isolated["env"]["SAFE"] == "1"
    assert "Authorization" not in isolated["headers"]
    assert "secret_refs" not in isolated
    assert isolated["blocked_secret_refs"] == ["github_token"]
    assert synth_token not in json.dumps(isolated)

    with pytest.raises(McpSecretIsolationError, match="github_token"):
        resolve_mcp_server_secrets(
            repo_cfg,
            user_store,
            origin=MCP_ORIGIN_REPO_PLUGIN,
            raise_on_violation=True,
        )


# ---- 4. H08-S06-02: Keymap conflict detection, caching, debounce, /keys, doctor ----


def test_keymap_conflicts_os_multiplexers_cache_debounce_and_doctor() -> None:
    assert normalize_chord("Ctrl-S") == "ctrl+s"
    assert normalize_chord("C-b") == "ctrl+b"
    assert normalize_chord("Shift+Ctrl+V") == "ctrl+shift+v"

    # Linux + tmux detects ctrl+s (linux/tmux) and ctrl+b (tmux prefix).
    snap_tmux = detect_keymap_conflicts(
        env={"TMUX": "/tmp/tmux-1000/default,123,0", "TERM": "tmux-256color"},
        platform_name="linux",
    )
    chords_layers = {(c.chord, c.conflicting_layer) for c in snap_tmux.conflicts}
    assert ("ctrl+b", "tmux") in chords_layers
    assert ("ctrl+s", "linux") in chords_layers

    # macOS + kitty detects ctrl+space (macos) and ctrl+shift+v (kitty).
    snap_macos = detect_keymap_conflicts(
        env={"KITTY_WINDOW_ID": "1", "TERM": "xterm-kitty"},
        platform_name="darwin",
    )
    macos_layers = {(c.chord, c.conflicting_layer) for c in snap_macos.conflicts}
    assert ("ctrl+space", "macos") in macos_layers
    assert ("ctrl+shift+v", "kitty") in macos_layers

    # GNU Screen detects ctrl+a.
    snap_screen = detect_keymap_conflicts(
        env={"STY": "1234.pts-0.host", "TERM": "screen"},
        platform_name="linux",
    )
    assert any(c.chord == "ctrl+a" and c.conflicting_layer == "screen" for c in snap_screen.conflicts)

    # Windows + Alacritty detects windows & alacritty layers.
    snap_win = detect_keymap_conflicts(
        env={"ALACRITTY_WINDOW_ID": "42"},
        platform_name="win32",
    )
    assert any(c.conflicting_layer == "alacritty" for c in snap_win.conflicts)
    assert any(c.conflicting_layer == "windows" for c in snap_win.conflicts)

    # One-time debounced notification keyed by conflict-set signature.
    cache = KeymapConflictCache()
    first = maybe_notify_keymap_conflicts(
        env={"TMUX": "1"},
        platform_name="linux",
        cache=cache,
    )
    second = maybe_notify_keymap_conflicts(
        env={"TMUX": "1"},
        platform_name="linux",
        cache=cache,
    )
    assert first is not None and "keymap_conflicts" in first
    assert second is None

    # A different conflict set produces a new signature and notifies once.
    third = maybe_notify_keymap_conflicts(
        env={"STY": "1"},
        platform_name="linux",
        cache=cache,
    )
    assert third is not None and third != first

    # Doctor export.
    diag = diagnose_keymap_conflicts(env={"TMUX": "1"}, platform_name="linux", cache=cache)
    assert diag["check"] == "keymap_conflicts"
    assert diag["status"] == "warn"
    assert diag["conflict_count"] > 0
    assert diag["ok"] is False  # high-severity conflicts present
    assert isinstance(diag["conflicts"], list)

    # Custom conflict-free bindings report ok.
    clean_diag = diagnose_keymap_conflicts(
        bindings=[Keybinding("f12", "custom_action")],
        env={},
        platform_name="linux",
        cache=cache,
    )
    assert clean_diag["ok"] is True
    assert clean_diag["status"] == "ok"
    assert clean_diag["conflict_count"] == 0


def test_keys_slash_command_in_chat_repl(tmp_path: Path) -> None:
    state = _make_state(tmp_path)
    out: list[str] = []
    should_exit, code = _handle_slash(state, "/keys", out.append)
    assert (should_exit, code) == (False, 0)
    assert "keymap (" in out[-1]

    _handle_slash(state, "/keys refresh", out.append)
    assert "keymap (" in out[-1]

    _handle_slash(state, "/help", out.append)
    assert "/btw" in out[-1] and "/keys" in out[-1]


# ---- 5. H08-S07-02: ANSI sanitization ----


def test_ansi_sanitize_strips_dangerous_sequences_and_optionally_keeps_sgr() -> None:
    # OSC 52 clipboard hijack + OSC 2 title spoof
    osc52 = "hello \x1b]52;c;cHduZWQ=\x07world\x1b]2;fake title\x1b\\"
    assert sanitize_terminal_output(osc52) == "hello world"
    assert sanitize_terminal_output(osc52, allow_sgr=True) == "hello world"
    assert contains_dangerous_ansi(osc52) is True

    # CSI cursor move / screen clear / line erase
    csi_attack = "\x1b[2J\x1b[Hspoofed\x1b[1A\x1b[K"
    assert sanitize_terminal_output(csi_attack) == "spoofed"
    assert sanitize_terminal_output(csi_attack, allow_sgr=True) == "spoofed"

    # DCS, APC, PM, SOS control strings
    ctrl_strings = "A\x1bP+q544e\x1b\\B\x1b_apc payload\x1b\\C\x1b^pm payload\x1b\\D\x1bXsos\x1b\\E"
    assert sanitize_terminal_output(ctrl_strings) == "ABCDE"

    # Raw \r, \x07 (BEL), stray \x1b, CRLF normalization
    raw_ctrl = "line1\r\nfake\roverwrite\x07\x1b"
    assert sanitize_terminal_output(raw_ctrl) == "line1\nfakeoverwrite"

    # Safe SGR colors preserved ONLY when allow_sgr=True
    colored = "\x1b[1;32mPASS\x1b[0m \x1b[2Jdanger\x1b]52;c;abc\x07"
    assert sanitize_terminal_output(colored, allow_sgr=False) == "PASS danger"
    assert sanitize_terminal_output(colored, allow_sgr=True) == "\x1b[1;32mPASS\x1b[0m danger"

    # Kind-specific helpers
    assert sanitize_command_output(colored, allow_sgr=True) == "\x1b[1;32mPASS\x1b[0m danger"
    assert sanitize_model_reply(colored, allow_sgr=False) == "PASS danger"
    assert sanitize_reasoning("\x1b[31mthought\x1b[0m") == "thought"
    assert render_chat_output("\x1b[31mthought\x1b[0m", kind="reasoning") == "thought"
    assert render_chat_output(colored, kind="command", allow_sgr=True) == "\x1b[1;32mPASS\x1b[0m danger"
    assert render_chat_output(colored, kind="reply") == "PASS danger"


def test_chat_repl_sanitizes_model_report_summary(cfg, monkeypatch) -> None:
    deps, _ = make_deps(FakeModel([]), FakeBridge())

    def malicious_run_task(_cfg, _deps, _task, sid):
        return Report(
            summary="ok\x1b]52;c;ZXZpbA==\x07\x1b[2J!",
            partial=False,
            stop_reason="finish",
            steps=1,
            usd=0.0,
            session=sid,
            diff={"note": "diff\x1b[Hclean\r\x07"},
        )

    monkeypatch.setattr(chat_repl, "run_task", malicious_run_task)
    out: list[str] = []
    cmds = iter(["check", "/exit"])
    code = chat_repl.run_chat_repl(
        cfg,
        deps,
        input_fn=lambda _: next(cmds),
        out_fn=out.append,
        approval_mode="smart",
        blocking_turn=True,
    )
    assert code == 0
    summary_line = next(line for line in out if line.startswith("итог:"))
    assert "\x1b" not in summary_line
    assert "\x07" not in summary_line
    assert "\r" not in summary_line
    assert "итог: ok!" in summary_line
    assert "diffclean" in summary_line
