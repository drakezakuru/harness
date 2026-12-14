"""Comprehensive unit tests for 0.1.4.3 Wave 1 Zone Z3-SHADOW-LEDGER-CRON.

Covers:
- H08-S03-06: Consolidated bare-ish shadow git store (`shadow_git.py` + `snapshot.py`)
- H08-S07-05: MCP Ledger with marker blocks, user precedence & startup hash check (`mcp_ledger.py`)
- H08-S07-09: Cron idempotent turn_id accounting, focus_wait, L1 presets & public_safe_text
- H08-S05-07: Lightweight TTSR (Time-Traveling Stream Rules) (`ttsr.py` + `hooks.py`)
"""

from __future__ import annotations

import ast
import os
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from sqwidix.cron_runner import (
    detect_l1_preset_command_violation,
    run_cron_tick,
)
from sqwidix.cron_store import (
    CronDeliveryDispatcher,
    CronPresetViolationError,
    CronStore,
    CronStoreError,
    check_l1_preset_action,
    enforce_l1_preset_action,
    get_l1_preset_policy,
    public_safe_text,
)
from sqwidix.hooks import HookEngine, ttsr_interrupt_to_hook_result
from sqwidix.mcp_ledger import (
    McpLedger,
    McpLedgerError,
    apply_marker_block,
    compute_extension_hash,
    marker_begin,
    marker_end,
    parse_marker_blocks,
    remove_marker_block,
    verify_startup_extension_hashes,
)
from sqwidix.shadow_git import (
    SAFE_GIT_FLAGS,
    ShadowGitStore,
    prune_orphan_refs,
    sanitize_git_env,
)
from sqwidix.snapshot import capture_shadow_snapshot, restore_shadow_snapshot
from sqwidix.ttsr import TtsrEngine, TtsrInterrupt, TtsrRule


def _count_loose_objects(objects_dir: Path) -> int:
    count = 0
    if not objects_dir.is_dir():
        return 0
    for sub in objects_dir.iterdir():
        if sub.is_dir() and len(sub.name) == 2 and sub.name not in ("in", "pa"):
            count += sum(1 for item in sub.iterdir() if item.is_file())
    return count


# ===========================================================================
# 1. H08-S03-06: Consolidated bare-ish ShadowGitStore + orphan ref pruning
# ===========================================================================


def test_shadow_git_sanitize_env_strips_all_inherited_git_vars(tmp_path: Path) -> None:
    polluted = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "GIT_DIR": "/evil/git_dir",
        "GIT_WORK_TREE": "/evil/work_tree",
        "GIT_INDEX_FILE": "/evil/index",
        "GIT_OBJECT_DIRECTORY": "/evil/objects",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": "/evil/alt",
        "GIT_CONFIG_PARAMETERS": "'core.fsmonitor=evil'",
        "GIT_SSH_COMMAND": "echo pwned",
        "git_lowercase_var": "should_be_stripped",
    }
    store_dir = tmp_path / "shadow.git"
    ws_dir = tmp_path / "ws"
    idx_file = tmp_path / "priv" / "index"

    cleaned = sanitize_git_env(
        polluted,
        git_dir=store_dir,
        work_tree=ws_dir,
        index_file=idx_file,
    )
    assert cleaned["PATH"] == "/usr/bin:/bin"
    assert cleaned["GIT_DIR"] == str(store_dir)
    assert cleaned["GIT_WORK_TREE"] == str(ws_dir)
    assert cleaned["GIT_INDEX_FILE"] == str(idx_file)
    assert cleaned["GIT_TERMINAL_PROMPT"] == "0"
    assert cleaned["GIT_CONFIG_NOSYSTEM"] == "1"
    for forbidden in (
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_CONFIG_PARAMETERS",
        "GIT_SSH_COMMAND",
        "git_lowercase_var",
    ):
        assert forbidden not in cleaned


def test_shadow_git_deduplicates_objects_across_projects_and_worktrees(tmp_path: Path) -> None:
    store_dir = tmp_path / "shared-shadow.git"
    proj_a = tmp_path / "project_a"
    proj_b = tmp_path / "project_b"
    proj_a.mkdir()
    proj_b.mkdir()

    shared_payload = "identical content across projects and worktrees\n" * 50
    (proj_a / "common.txt").write_text(shared_payload, encoding="utf-8")
    (proj_a / "only_a.txt").write_text("alpha\n", encoding="utf-8")
    (proj_b / "common.txt").write_text(shared_payload, encoding="utf-8")

    # Initialize proj_a as a real git repo with a linked worktree to test worktree isolation.
    subprocess.run(["git", "init", "-q"], cwd=proj_a, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=proj_a, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=proj_a, check=True)
    subprocess.run(["git", "add", "."], cwd=proj_a, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=proj_a, check=True)
    wt_dir = tmp_path / "project_a_wt"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "wt-branch", str(wt_dir)], cwd=proj_a, check=True)

    captured_cmds: list[list[str]] = []
    captured_envs: list[dict[str, str]] = []
    real_run = subprocess.run

    def _spy_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_cmds.append(list(cmd))
        captured_envs.append(dict(kwargs.get("env") or {}))
        return real_run(cmd, **kwargs)

    # Pollute base_env with hostile GIT_* variables to verify full stripping.
    hostile_env = dict(os.environ)
    hostile_env["GIT_DIR"] = "/nonexistent/hostile"
    hostile_env["GIT_INDEX_FILE"] = "/nonexistent/hostile-index"
    hostile_env["GIT_CONFIG_PARAMETERS"] = "'core.fsmonitor=true'"

    snap_a_simple = capture_shadow_snapshot(
        proj_a,
        store_dir,
        session_id="sess-a",
        snapshot_id="s1",
        mode="simple",
        base_env=hostile_env,
        runner=_spy_run,
    )
    assert snap_a_simple.mode == "simple"
    assert snap_a_simple.index_file_mode == 0o600
    assert (stat.S_IMODE(store_dir.stat().st_mode) & 0o777) == 0o700

    # Verify SAFE_GIT_FLAGS and sanitized GIT_* env on every git call.
    assert captured_cmds
    for cmd in captured_cmds:
        assert cmd[1 : 1 + len(SAFE_GIT_FLAGS)] == list(SAFE_GIT_FLAGS)
    for env in captured_envs:
        assert env.get("GIT_DIR") == str(store_dir)
        assert "GIT_CONFIG_PARAMETERS" not in env

    # Capture project_a worktree in advanced mode -> identical tree_sha!
    snap_wt_adv = capture_shadow_snapshot(
        wt_dir,
        store_dir,
        session_id="sess-wt",
        snapshot_id="s1",
        mode="advanced",
        base_env=hostile_env,
    )
    assert snap_wt_adv.mode == "advanced"
    assert snap_wt_adv.tree_sha == snap_a_simple.tree_sha

    objs_after_wt = _count_loose_objects(store_dir / "objects")
    # Capture project_b with identical common.txt -> blob is deduplicated in shared objects/.
    snap_b = capture_shadow_snapshot(
        proj_b,
        store_dir,
        session_id="sess-b",
        snapshot_id="s1",
        mode="simple",
    )
    objs_after_b = _count_loose_objects(store_dir / "objects")
    # Only a new tree + new commit (2 objects) are added; common.txt blob is deduplicated!
    assert objs_after_b - objs_after_wt == 2

    # Mutate project_b and restore from shadow snapshot.
    (proj_b / "common.txt").write_text("corrupted\n", encoding="utf-8")
    (proj_b / "extra.txt").write_text("remove me\n", encoding="utf-8")
    touched = restore_shadow_snapshot(proj_b, store_dir, snap_b, clean_extra_files=True)
    assert "common.txt" in touched
    assert "extra.txt" in touched
    assert (proj_b / "common.txt").read_text(encoding="utf-8") == shared_payload
    assert not (proj_b / "extra.txt").exists()


def test_shadow_git_prune_orphan_refs_keeps_active_and_recent(tmp_path: Path) -> None:
    store_dir = tmp_path / "shadow.git"
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("hello\n", encoding="utf-8")

    store = ShadowGitStore(store_dir)
    now_ts = 1_700_000_000.0
    old_ts = now_ts - 10 * 86400
    recent_ts = now_ts - 3600

    ref_active_old = store.capture_snapshot(ws, session_id="sess-active", snapshot_id="s1", created_at=old_ts)
    ref_orphan_old = store.capture_snapshot(ws, session_id="sess-orphan", snapshot_id="s1", created_at=old_ts)
    ref_recent = store.capture_snapshot(ws, session_id="sess-recent", snapshot_id="s1", created_at=recent_ts)

    res = prune_orphan_refs(
        store_dir,
        active_session_ids=["sess-active"],
        max_age_s=7 * 86400,
        now=now_ts,
    )
    assert res.pruned_refs == (ref_orphan_old.ref_name,)
    assert res.kept_active_refs == (ref_active_old.ref_name,)
    assert res.kept_recent_refs == (ref_recent.ref_name,)

    remaining = {name for name, _, _ in store.list_refs()}
    assert ref_active_old.ref_name in remaining
    assert ref_recent.ref_name in remaining
    assert ref_orphan_old.ref_name not in remaining


# ===========================================================================
# 2. H08-S07-05: MCP Ledger (marker blocks, user precedence, startup hashes)
# ===========================================================================


def test_mcp_ledger_marker_blocks_user_precedence_and_clean_uninstall(tmp_path: Path) -> None:
    ledger_path = tmp_path / "mcp_ledger.json"
    config_path = tmp_path / "mcp.toml"
    user_header = '[mcp_servers."github"]\ncommand = "user-gh-mcp"\n'
    config_path.write_text(user_header, encoding="utf-8")

    ext_a = tmp_path / "ext_alpha"
    ext_a.mkdir()
    (ext_a / "plugin.py").write_text("VERSION = 1\n", encoding="utf-8")

    ext_b = tmp_path / "ext_beta.py"
    ext_b.write_text("BETA = True\n", encoding="utf-8")

    ledger = McpLedger(ledger_path, config_path=config_path)
    ledger.set_user_server("github", {"command": "user-gh-mcp", "args": ["--user"]})

    # Plugin alpha attempts to register 'github' (user collision) and 'alpha_srv'.
    res_a = ledger.install_plugin(
        "alpha",
        {
            "github": {"command": "plugin-gh-mcp"},
            "alpha_srv": {"command": "alpha-bin"},
        },
        extension_path=ext_a,
    )
    assert res_a.installed == ("alpha_srv",)
    assert len(res_a.skipped_conflicts) == 1
    assert res_a.skipped_conflicts[0].server_name == "github"
    assert res_a.skipped_conflicts[0].existing_owner == "user"
    assert res_a.skipped_conflicts[0].reason == "user_entry_precedence"
    assert res_a.digest == compute_extension_hash(ext_a)

    # Plugin beta installs 'beta_srv' and collides with alpha on 'alpha_srv'.
    res_b = ledger.install_plugin(
        "beta",
        {
            "alpha_srv": {"command": "beta-hijack"},
            "beta_srv": {"command": "beta-bin"},
        },
        extension_path=ext_b,
    )
    assert res_b.installed == ("beta_srv",)
    assert len(res_b.skipped_conflicts) == 1
    assert res_b.skipped_conflicts[0].existing_owner == "plugin:alpha"

    effective = ledger.effective_servers()
    assert effective["github"]["command"] == "user-gh-mcp"
    assert effective["github"]["_owner"] == "user"
    assert effective["alpha_srv"]["command"] == "alpha-bin"
    assert effective["beta_srv"]["command"] == "beta-bin"

    cfg_text = config_path.read_text(encoding="utf-8")
    assert user_header.strip() in cfg_text
    assert marker_begin("alpha") in cfg_text
    assert marker_end("alpha") in cfg_text
    assert marker_begin("beta") in cfg_text
    blocks = parse_marker_blocks(cfg_text)
    assert set(blocks) == {"alpha", "beta"}
    assert "alpha_srv" in blocks["alpha"]
    assert "github" not in blocks["alpha"]

    # Uninstall alpha -> removes ONLY alpha's entries and marker block.
    un_res = ledger.uninstall_plugin("alpha")
    assert un_res.removed == ("alpha_srv",)
    assert un_res.preserved_user_entries == ("github",)
    assert un_res.preserved_other_plugins == ("beta",)

    after_effective = ledger.effective_servers()
    assert "github" in after_effective and after_effective["github"]["_owner"] == "user"
    assert "alpha_srv" not in after_effective
    assert "beta_srv" in after_effective

    after_cfg = config_path.read_text(encoding="utf-8")
    assert user_header.strip() in after_cfg
    assert marker_begin("alpha") not in after_cfg
    assert marker_begin("beta") in after_cfg


def test_mcp_ledger_startup_extension_hash_verification(tmp_path: Path) -> None:
    ledger_path = tmp_path / "mcp_ledger.json"
    ext_ok = tmp_path / "plugin_ok.py"
    ext_tamper = tmp_path / "plugin_tamper.py"
    ext_missing = tmp_path / "plugin_missing.py"
    ext_ok.write_text("print('ok')\n", encoding="utf-8")
    ext_tamper.write_text("print('v1')\n", encoding="utf-8")
    ext_missing.write_text("print('gone')\n", encoding="utf-8")

    ledger = McpLedger(ledger_path)
    ledger.install_plugin("p-ok", {"s1": {"command": "c1"}}, extension_path=ext_ok)
    ledger.install_plugin("p-tamper", {"s2": {"command": "c2"}}, extension_path=ext_tamper)
    ledger.install_plugin("p-missing", {"s3": {"command": "c3"}}, extension_path=ext_missing)

    # All clean initially.
    report_clean = verify_startup_extension_hashes(ledger_path)
    assert report_clean.ok is True
    assert len(report_clean.verified) == 3
    assert report_clean.mismatches == ()
    assert report_clean.missing == ()

    # Tamper one extension and delete another.
    ext_tamper.write_text("print('tampered!')\n", encoding="utf-8")
    ext_missing.unlink()

    report_bad = verify_startup_extension_hashes(ledger_path)
    assert report_bad.ok is False
    assert [v.plugin_id for v in report_bad.verified] == ["p-ok"]
    assert [m.plugin_id for m in report_bad.mismatches] == ["p-tamper"]
    assert report_bad.mismatches[0].status == "mismatch"
    assert [m.plugin_id for m in report_bad.missing] == ["p-missing"]
    assert report_bad.missing[0].status == "missing"

    # Marker helpers round-trip check.
    txt = apply_marker_block("user = 1\n", "demo", "k = 2")
    assert parse_marker_blocks(txt) == {"demo": "k = 2"}
    assert remove_marker_block(txt, "demo") == "user = 1\n"

    with pytest.raises(McpLedgerError):
        ledger.install_plugin("../bad", {})


# ===========================================================================
# 3. H08-S07-09: Cron idempotent turn_id, focus_wait, L1 presets, public_safe_text
# ===========================================================================


def test_cron_idempotent_turn_id_accounting_on_retries(tmp_path: Path) -> None:
    store = CronStore(tmp_path / "cron_state")
    store.save_job({"job_id": "job-retry", "enabled": True, "steps": 4, "seconds": 30})

    first = store.record_turn_accounting("job-retry", "turn-001", steps=4, seconds=12.5)
    assert first.duplicate is False
    assert first.added_steps == 4
    assert first.added_seconds == 12.5
    assert first.total_steps == 4
    assert first.total_seconds == 12.5

    # Duplicate retry with the same turn_id must NOT double-count A20 steps/seconds.
    retry = store.record_turn_accounting("job-retry", "turn-001", steps=4, seconds=12.5)
    assert retry.duplicate is True
    assert retry.added_steps == 0
    assert retry.added_seconds == 0.0
    assert retry.total_steps == 4
    assert retry.total_seconds == 12.5

    # Distinct turn_id increments normally.
    second = store.record_turn_accounting("job-retry", "turn-002", steps=2, seconds=5.0)
    assert second.duplicate is False
    assert second.total_steps == 6
    assert second.total_seconds == 17.5

    # complete_occurrence with duplicate turn_id records 0 counted steps/seconds on retry.
    ts = "2026-12-14T10:00:00Z"
    e1 = store.complete_occurrence("job-retry", ts, "completed", steps=3, seconds=9, turn_id="turn-occ-1")
    e2 = store.complete_occurrence("job-retry", ts, "completed", steps=3, seconds=9, turn_id="turn-occ-1")
    assert e1.steps == 3 and e1.seconds == 9.0
    assert e2.steps == 0 and e2.seconds == 0.0
    totals = store.get_turn_accounting("job-retry")
    assert totals["total_steps"] == 9
    assert totals["total_seconds"] == 26.5


def test_cron_focus_wait_skips_with_zero_a20_budget_until_watermark_changes(tmp_path: Path) -> None:
    store = CronStore(tmp_path / "cron_state")
    store.set_scheduler_enabled(True)
    store.save_job(
        {
            "job_id": "watch-repo",
            "enabled": True,
            "rrule": "FREQ=DAILY",
            "at": "12:00",
            "steps": 5,
            "seconds": 60,
            "focus_wait": True,
        }
    )

    calls: list[str] = []

    def _runner(payload: dict[str, Any], dt: datetime) -> tuple[bool, str]:
        calls.append(dt.isoformat())
        return True, "processed new signal"

    # Seed watermark "sig-1" -> probe returns same "sig-1" -> focus_wait skips with 0 steps/seconds.
    store.set_focus_watermark("watch-repo", "sig-1")
    t1 = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
    rep1 = run_cron_tick(
        store,
        now_utc=t1,
        task_runner=_runner,
        signal_probe=lambda _job: "sig-1",
    )
    assert calls == []
    assert len(rep1.skipped_focus_wait) == 1
    assert rep1.executed == ()
    hist1 = store.list_history("watch-repo")
    assert hist1[0].status == "skipped_focus_wait"
    assert hist1[0].steps == 0
    assert hist1[0].seconds == 0.0

    # New signal "sig-2" arrives on next slot -> runs and updates watermark.
    t2 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
    rep2 = run_cron_tick(
        store,
        now_utc=t2,
        task_runner=_runner,
        signal_probe=lambda _job: "sig-2",
    )
    assert len(calls) == 1
    assert len(rep2.executed) == 1
    assert rep2.executed[0].status == "completed"
    assert store.get_focus_watermark("watch-repo") == "sig-2"


def test_cron_l1_presets_enforce_restrictions(tmp_path: Path) -> None:
    assert get_l1_preset_policy("report_only").allow_draft is False
    assert get_l1_preset_policy("draft_only").allow_draft is True
    assert get_l1_preset_policy("watch_only").allow_write is False

    assert check_l1_preset_action("report_only", "report")[0] is True
    assert check_l1_preset_action("report_only", "draft")[0] is False
    assert check_l1_preset_action("draft_only", "draft")[0] is True
    assert check_l1_preset_action("draft_only", "write")[0] is False
    assert check_l1_preset_action("watch_only", "watch")[0] is True
    assert check_l1_preset_action("watch_only", "publish")[0] is False

    with pytest.raises(CronPresetViolationError):
        enforce_l1_preset_action("report_only", "delete")

    assert detect_l1_preset_command_violation("report_only", "git status") is None
    assert detect_l1_preset_command_violation("report_only", "rm -rf build/") is not None
    assert detect_l1_preset_command_violation("watch_only", "git commit -m nope") is not None
    assert detect_l1_preset_command_violation("draft_only", "echo hi > out.txt") is not None

    store = CronStore(tmp_path / "cron_state")
    store.set_scheduler_enabled(True)
    with pytest.raises(CronStoreError):
        store.save_job({"job_id": "bad-preset", "enabled": True, "preset": "root_admin"})

    store.save_job(
        {
            "job_id": "l1-refuse",
            "enabled": True,
            "rrule": "FREQ=DAILY",
            "at": "14:00",
            "preset": "report_only",
            "command": "rm -f /tmp/foo",
            "steps": 3,
            "seconds": 30,
        }
    )
    t1 = datetime(2026, 12, 14, 14, 0, 0, tzinfo=timezone.utc)
    rep = run_cron_tick(store, now_utc=t1, task_runner=lambda _p, _d: (True, "should not run"))
    assert len(rep.executed) == 1
    assert rep.executed[0].status == "refused"
    assert rep.executed[0].steps == 0
    assert rep.executed[0].seconds == 0


def test_public_safe_text_redacts_secrets_paths_and_internal_metadata(tmp_path: Path) -> None:
    # Build synthetic secret-like token dynamically without putting forbidden literal prefixes in source.
    synth_key = "".join(["s", "k", "-", "proj", "1234567890abcdefghijklmnop"])
    raw = (
        f"Summary for /home/alice/secret-repo/app.py and C:\\Users\\Alice\\proj\\main.py "
        f"with token {synth_key} execution_id=exec12345 claim_id=clm999 owner_pid=4242 "
        f"<dead-end-note>tried bad path</dead-end-note> [internal:debug=1]"
    )
    cleaned = public_safe_text(raw, workspace_paths=[tmp_path])
    assert synth_key not in cleaned
    assert "/home/alice" not in cleaned
    assert "C:\\Users\\Alice" not in cleaned
    assert "exec12345" not in cleaned
    assert "clm999" not in cleaned
    assert "4242" not in cleaned
    assert "tried bad path" not in cleaned
    assert "[internal:debug=1]" not in cleaned
    assert "<path>" in cleaned

    # Telegram delivery automatically applies public_safe_text to summaries.
    store = CronStore(tmp_path / "cron_state")
    sent_messages: list[str] = []

    class _FakeNotifier:
        def send(self, message: str) -> bool:
            sent_messages.append(message)
            return True

    dispatcher = CronDeliveryDispatcher(store, notifier=_FakeNotifier())
    res = dispatcher.dispatch(
        "pub-job",
        "2026-12-14T15:00:00Z",
        "completed",
        summary=f"Done at /home/alice/work execution_id=abc123 key={synth_key}",
        channel="telegram",
    )
    assert res.ok is True
    assert len(sent_messages) == 1
    assert "/home/alice/work" not in sent_messages[0]
    assert "abc123" not in sent_messages[0]
    assert synth_key not in sent_messages[0]


# ===========================================================================
# 4. H08-S05-07: Lightweight TTSR (Time-Traveling Stream Rules) + hooks.py
# ===========================================================================


def test_ttsr_regex_and_ast_mid_stream_interrupt_and_retry_cap() -> None:
    engine = TtsrEngine(retry_cap=2)
    engine.register_rule(
        TtsrRule(
            rule_id="no-todo-placeholder",
            pattern=r"\bTODO_PLACEHOLDER\b",
            reminder="Replace TODO_PLACEHOLDER with complete implementation.",
        )
    )
    engine.register_rule(
        TtsrRule(
            rule_id="no-eval-call",
            ast_call_names=("eval", "exec"),
            reminder="Never call eval() or exec() in generated Python code.",
        )
    )
    engine.register_rule(
        TtsrRule(
            rule_id="no-wildcard-import",
            ast_predicate=lambda n: isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names),
            reminder="Avoid wildcard imports; import explicit names.",
        )
    )

    session = engine.create_session()

    # Partial chunks before trigger -> None
    assert session.feed("Here is the code:\n```python\ndef f(x):\n") is None
    # Partial incomplete syntax must not raise SyntaxError
    assert session.feed("    y = ") is None
    # Forbidden AST call arrives mid-stream -> immediate TtsrInterrupt with retry=True
    hit1 = session.feed("eval(x)\n```\n")
    assert isinstance(hit1, TtsrInterrupt)
    assert hit1.rule_id == "no-eval-call"
    assert hit1.condition_kind == "ast"
    assert hit1.retry is True
    assert hit1.retry_step == 1
    assert hit1.retry_cap == 2
    assert "[TTSR REMINDER:no-eval-call]" in hit1.injected_context

    # Clean retry: reset stream and inject reminder into context.
    session.reset_stream()
    retry_ctx = session.build_retry_context([{"role": "user", "content": "Write f(x)"}])
    assert len(retry_ctx) == 2
    assert "Never call eval() or exec()" in retry_ctx[-1]["content"]

    # Second violation (regex) -> still within cap (step 2 <= 2)
    hit2 = session.feed("def f(x):\n    return TODO_PLACEHOLDER\n")
    assert hit2 is not None
    assert hit2.rule_id == "no-todo-placeholder"
    assert hit2.condition_kind == "regex"
    assert hit2.retry is True
    assert hit2.retry_step == 2

    # Third violation (AST predicate) -> exceeds A20 retry_cap=2 -> retry=False
    session.reset_stream()
    hit3 = session.feed("```python\nfrom math import *\n```\n")
    assert hit3 is not None
    assert hit3.rule_id == "no-wildcard-import"
    assert hit3.condition_kind == "ast"
    assert hit3.retry is False
    assert hit3.retry_step == 3

    hook_res = ttsr_interrupt_to_hook_result(hit3)
    assert hook_res.allow is False
    assert hook_res.continue_processing is False
    assert hook_res.stop_reason == "ttsr_retry_cap_reached"


def test_hooks_engine_optional_ttsr_registration() -> None:
    engine = HookEngine(install_loop_guard=False)
    assert engine.ttsr_engine is None
    assert engine.create_ttsr_session() is None

    engine.register_ttsr_rule(
        TtsrRule(
            rule_id="no-hardcoded-pass",
            pattern=r"PASS_LITERAL_BAD",
            reminder="Do not hardcode credentials.",
        ),
        retry_cap=2,
    )
    assert engine.ttsr_engine is not None
    sess = engine.create_ttsr_session()
    assert sess is not None
    assert sess.feed("safe chunk ") is None
    hit = sess.feed("PASS_LITERAL_BAD")
    assert hit is not None
    assert hit.retry is True
    hook_res = ttsr_interrupt_to_hook_result(hit)
    assert hook_res.allow is False
    assert hook_res.decision == "block"
    assert hook_res.continue_processing is True
    assert "Do not hardcode credentials." in hook_res.additional_context
