"""Comprehensive tests for Wave 2 Zone Z1B-SAFETY-GUARD (Sqwidix 0.1.4.1).

Covers:
1. H08-S04-14: Closed-world secret-dump hold (`_shell_secret_dumps.py` + `GitHold`)
2. H08-S06-01: Two-stage deterministic `destructive_command_refusal` (Deny + Reflect)
3. H08-S06-08: Git metadata write protection (worktree `gitdir:`, foreign hardlinks `st_nlink > 1`)
4. H08-S08-08: Host-side MCP tool risk classification & workspace vs unconditional secrets
5. H08-S10-01: Exact normalized command+args grant binding & `neverBlanket` (without auto `git stash`)
6. H08-S10-05: Canonical path checking (`realpath` + nearest existing parent) for memory notes
               and shell read-only `inspect` vs `mutate` split.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from conftest import make_config
from sqwidix._shell_secret_dumps import (
    DEFAULT_GIT_HOLD,
    DEFAULT_SECRET_DUMP_GUARD,
    GitHold,
    SecretDumpHold,
    check_shell_secret_dump,
    is_shell_secret_dump,
)
from sqwidix.actions import Action
from sqwidix.approvals import ConfirmationReason
from sqwidix.mcp import (
    MCP_RISK_HIGH_RISK,
    MCP_RISK_MUTATING,
    MCP_RISK_READ_ONLY,
    McpGate,
    McpServerConfig,
    classify_mcp_tool_risk,
)
from sqwidix.memory import (
    MemoryError,
    MemoryNoteStore,
    read_memory_note,
    resolve_memory_note_path,
    search_memory_notes,
)
from sqwidix.safety import (
    REFUSAL_ALLOW,
    REFUSAL_DENY,
    REFUSAL_REFLECT,
    SHELL_ACCESS_INSPECT,
    SHELL_ACCESS_MUTATE,
    DestructiveRefusalGuard,
    canonicalize_path,
    classify_path_sensitivity,
    classify_shell_access,
    danger_reason,
    destructive_command_refusal,
    is_git_metadata_write_blocked,
    is_never_blanket,
    is_path_within,
    is_read_only_shell_inspect,
    is_unconditional_secret_path,
    neverBlanket,
    never_blanket_reason,
    normalize_grant_command,
    resolve_git_dirs,
    secret_reason,
)
from sqwidix.saved_approvals import (
    CHOICE_ALWAYS,
    CHOICE_ONCE,
    EVENT_SAVE_REFUSED,
    SavedApprovals,
    approval_pattern,
)


# ===========================================================================
# 1. H08-S04-14: Closed-world secret-dump hold (`_shell_secret_dumps` + `GitHold`)
# ===========================================================================


@pytest.mark.parametrize(
    "cmd,expected_cat",
    [
        ("cat .env", "env_file"),
        ("head -n 20 ./app/.env.production", "env_file"),
        ("grep TOKEN .env.local", "env_file"),
        ('c"a"t .e\\nv', "env_file"),
        ("cat ~/.netrc", "netrc_file"),
        ("less /home/user/.netrc", "netrc_file"),
        ("cat ~/.git-credentials", "git_credentials_file"),
        ("cat .git/config", "git_config_file"),
        ("cat .git/config.worktree", "git_config_file"),
        ("cat ~/.gitconfig", "git_config_file"),
        ("git config --list", "git_config_command"),
        ("git config -l", "git_config_command"),
        ("git config --global --get user.token", "git_config_command"),
        ("git config --show-origin --list", "git_config_command"),
        ("git credential fill", "git_credential_command"),
        ("cat .harness/sessions/s1/session.jsonl", "harness_logs"),
        ("tail -f harness.log", "harness_logs"),
        ("cat .harness/approvals.json", "harness_logs"),
        ("printenv", "env_dump_command"),
        ("env | grep API", "env_dump_command"),
    ],
)
def test_h08_s04_14_secret_dump_hold_intercepts(cmd: str, expected_cat: str, tmp_path: Path) -> None:
    hold = check_shell_secret_dump(cmd)
    assert hold is not None
    assert hold.held is True
    assert hold.category == expected_cat
    assert hold.rule_id == "H08-S04-14"
    assert is_shell_secret_dump(cmd) is True
    assert hold.to_policy_dict()["held"] is True

    # Wired into safety.secret_reason for shell actions
    reason = secret_reason(Action("shell", {"command": cmd}), tmp_path)
    assert reason is not None
    assert expected_cat in reason


@pytest.mark.parametrize(
    "safe_cmd",
    [
        "git status",
        "git diff HEAD~1",
        "git log --oneline -n 5",
        "cat .env.example",
        "cat .env.sample",
        "cat ~/.ssh/id_rsa.pub",
        "ls -la src/",
        "pytest -q tests/test_memory.py",
    ],
)
def test_h08_s04_14_safe_commands_not_held(safe_cmd: str, tmp_path: Path) -> None:
    assert check_shell_secret_dump(safe_cmd) is None
    assert is_shell_secret_dump(safe_cmd) is False
    assert secret_reason(Action("shell", {"command": safe_cmd}), tmp_path) is None


def test_h08_s04_14_git_hold_direct() -> None:
    gh = GitHold()
    assert gh.is_held("git config --list") is True
    assert gh.is_held("cat .git/config") is True
    assert gh.is_held("cat ~/.gitconfig") is True
    assert gh.is_held("cat ~/.git-credentials") is True
    assert gh.is_held("git status") is False
    assert DEFAULT_GIT_HOLD.is_held("git config -l") is True
    assert DEFAULT_SECRET_DUMP_GUARD.is_held("cat .env") is True


# ===========================================================================
# 2. H08-S06-01: Two-stage deterministic `destructive_command_refusal`
# ===========================================================================


@pytest.mark.parametrize(
    "catastrophic_cmd",
    [
        "rm -rf /",
        "rm --recursive --force /",
        "rm -rf --no-preserve-root /",
        "rm -rf $HOME",
        "rm -rf ${HOME}/",
        "rm -rf ~",
        "rm -rf ~/.ssh",
        "rm -rf ~/.gnupg",
        "rm -rf /home/user/.ssh/id_rsa",
        "dd if=/dev/zero of=/dev/sda",
        "dd if=/dev/zero of=/dev/nvme0n1",
        "mkfs.ext4 /dev/disk2",
        "wipefs -a /dev/nvme0n1p1",
        "echo x > /dev/sda",
    ],
)
def test_h08_s06_01_stage1_unconditional_deny(catastrophic_cmd: str) -> None:
    # Even WITH an explicit justification, Stage 1 is ALWAYS unconditional Deny!
    res = destructive_command_refusal(catastrophic_cmd, justification="I really want to wipe this")
    assert res.decision == REFUSAL_DENY
    assert res.is_denied is True
    assert res.requires_justification is False


def test_h08_s06_01_stage2_reflect_and_blind_repeat_block(tmp_path: Path) -> None:
    cmd = "rm -rf ./build_cache"

    # First call without justification -> Reflect
    first = destructive_command_refusal(cmd)
    assert first.decision == REFUSAL_REFLECT
    assert first.is_reflect is True
    assert first.requires_justification is True

    # Whitespace-only justification is still rejected
    blank = destructive_command_refusal(cmd, justification="   ")
    assert blank.decision == REFUSAL_REFLECT

    # Explicit non-empty justification -> Allow (proceeds to JEV/confirmation)
    justified = destructive_command_refusal(cmd, justification="Clean stale build_cache before fresh release build")
    assert justified.decision == REFUSAL_ALLOW
    assert justified.is_allowed is True

    # Stateful guard blocks blind repeat calls without justification
    guard = DestructiveRefusalGuard()
    r1 = guard.evaluate(Action("shell", {"command": "git reset --hard HEAD~1"}))
    assert r1.decision == REFUSAL_REFLECT
    r2 = guard.evaluate(Action("shell", {"command": "git reset --hard HEAD~1"}))
    assert r2.decision == REFUSAL_DENY
    assert r2.category == "repeat_without_justification"

    # Providing explicit justification unblocks after reflection
    r3 = guard.evaluate(
        Action("shell", {"command": "git reset --hard HEAD~1", "justification": "Discard local scratch commit"})
    )
    assert r3.decision == REFUSAL_ALLOW

    # Wired into danger_reason
    assert danger_reason(Action("shell", {"command": "rm -rf /"}), tmp_path) is not None
    assert danger_reason(Action("shell", {"command": "rm -rf ./tmp_dir"}), tmp_path) is not None


# ===========================================================================
# 3. H08-S06-08: Git metadata write protection (worktree + hardlink aware)
# ===========================================================================


def test_h08_s06_08_normal_repo_git_metadata_protection(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    git_dir = ws / ".git"
    (git_dir / "hooks").mkdir(parents=True)
    (git_dir / "objects" / "ab").mkdir(parents=True)
    (git_dir / "refs" / "heads").mkdir(parents=True)
    (git_dir / "config").write_text("[core]\n", encoding="utf-8")
    (git_dir / "index").write_bytes(b"DIRC")

    # Protected metadata files & hooks/ are BLOCKED
    for blocked in (".git/config", ".git/config.worktree", ".git/commondir", ".git/hooks/pre-commit"):
        res = is_git_metadata_write_blocked(blocked, ws)
        assert res.allowed is False, f"Expected blocked for {blocked}"

    # Normal workflow paths (objects/, refs/, index) remain WRITABLE
    for allowed in (".git/objects/ab/cdef01", ".git/refs/heads/main", ".git/index"):
        res = is_git_metadata_write_blocked(allowed, ws)
        assert res.allowed is True, f"Expected allowed for {allowed}"


def test_h08_s06_08_worktree_gitdir_and_foreign_hardlink(tmp_path: Path) -> None:
    # Simulate main repo + linked worktree with `.git` pointer file and `commondir`
    main_git = tmp_path / "main" / ".git"
    wt_git = main_git / "worktrees" / "wt1"
    (main_git / "hooks").mkdir(parents=True)
    (main_git / "objects").mkdir(parents=True)
    (main_git / "refs" / "heads").mkdir(parents=True)
    (main_git / "config").write_text("[core]\n", encoding="utf-8")
    (main_git / "hooks" / "pre-commit").write_text("#!/bin/sh\n", encoding="utf-8")

    wt_git.mkdir(parents=True)
    (wt_git / "commondir").write_text("../..\n", encoding="utf-8")
    (wt_git / "config.worktree").write_text("[core]\n", encoding="utf-8")
    (wt_git / "index").write_bytes(b"DIRC")

    wt_ws = tmp_path / "wt1"
    wt_ws.mkdir()
    (wt_ws / ".git").write_text(f"gitdir: {wt_git}\n", encoding="utf-8")

    resolved_git, resolved_common = resolve_git_dirs(wt_ws)
    assert resolved_git == wt_git.resolve()
    assert resolved_common == main_git.resolve()

    # Overwriting `.git` pointer file itself is blocked
    assert is_git_metadata_write_blocked(".git", wt_ws).allowed is False

    # Writing to worktree config.worktree / commondir / common config / common hooks is blocked
    assert is_git_metadata_write_blocked(wt_git / "config.worktree", wt_ws).allowed is False
    assert is_git_metadata_write_blocked(wt_git / "commondir", wt_ws).allowed is False
    assert is_git_metadata_write_blocked(main_git / "config", wt_ws).allowed is False
    assert is_git_metadata_write_blocked(main_git / "hooks" / "pre-commit", wt_ws).allowed is False

    # Normal git workflow paths in worktree & common dir remain writable
    assert is_git_metadata_write_blocked(wt_git / "index", wt_ws).allowed is True
    assert is_git_metadata_write_blocked(main_git / "objects" / "00" / "1111", wt_ws).allowed is True
    assert is_git_metadata_write_blocked(main_git / "refs" / "heads" / "feat", wt_ws).allowed is True

    # Foreign hardlink (`st_nlink > 1`) inside workspace pointing to protected `.git/config` is blocked!
    hardlink_in_ws = wt_ws / "innocent_looking.txt"
    os.link(main_git / "config", hardlink_in_ws)
    hl_check = is_git_metadata_write_blocked(hardlink_in_ws, wt_ws)
    assert hl_check.allowed is False
    assert hl_check.is_hardlink_violation is True

    # Also caught via safety.danger_reason for write/edit actions
    assert danger_reason(Action("write", {"path": str(hardlink_in_ws), "content": "x"}), wt_ws) is not None


# ===========================================================================
# 4. H08-S08-08: Host-side MCP tool risk & workspace in ~/Documents or ~/Desktop
# ===========================================================================


def test_h08_s08_08_mcp_host_side_risk_never_trusts_readonly_hint_from_untrusted() -> None:
    custom_srv = McpServerConfig.from_dict({
        "name": "custom-untrusted",
        "transport": "stdio",
        "command": "custom-mcp",
        "allowed_tools": ["fetch_data", "delete_record"],
    })
    assert custom_srv.trusted is False

    # Unknown/custom/untrusted server claiming readOnlyHint=True MUST NOT be classified read_only
    r1 = classify_mcp_tool_risk(custom_srv, "fetch_data", read_only_hint=True)
    assert r1.risk_level == MCP_RISK_MUTATING
    assert r1.is_read_only is False
    assert r1.trusted_server is False
    assert r1.read_only_hint_ignored is True

    # High-risk tool name is ALWAYS high_risk even with readOnlyHint=True
    r2 = classify_mcp_tool_risk(custom_srv, "delete_record", read_only_hint=True)
    assert r2.risk_level == MCP_RISK_HIGH_RISK
    assert r2.is_high_risk is True
    assert r2.read_only_hint_ignored is True

    # Trusted server with host-verified read-only tool allowlist -> read_only
    trusted_srv = McpServerConfig.from_dict({
        "name": "official-docs",
        "transport": "stdio",
        "command": "docs-mcp",
        "allowed_tools": ["search_docs", "update_docs"],
        "trusted": True,
    })
    gate = McpGate(
        [custom_srv, trusted_srv],
        host_read_only_tools={"official-docs": ["search_docs"]},
    )
    assert gate.classify_tool("official-docs", "search_docs", read_only_hint=False).risk_level == MCP_RISK_READ_ONLY
    # Trusted server tool NOT in host_read_only_tools still ignores readOnlyHint=True
    unverified = gate.classify_tool("official-docs", "update_docs", read_only_hint=True)
    assert unverified.risk_level == MCP_RISK_MUTATING
    assert unverified.read_only_hint_ignored is True
    # Unknown server name fails closed to mutating
    unknown = gate.classify_tool("unknown-srv", "get_info", read_only_hint=True)
    assert unknown.risk_level == MCP_RISK_MUTATING
    assert unknown.read_only_hint_ignored is True


def test_h08_s08_08_workspace_in_documents_or_desktop_vs_unconditional_secrets(tmp_path: Path) -> None:
    desktop_ws = tmp_path / "Desktop" / "my-project"
    docs_ws = tmp_path / "Documents" / "notes-app"
    desktop_ws.mkdir(parents=True)
    docs_ws.mkdir(parents=True)

    # Normal files inside intentionally chosen ~/Desktop or ~/Documents workspace -> "workspace"
    assert classify_path_sensitivity(desktop_ws / "src" / "main.py", desktop_ws) == "workspace"
    assert classify_path_sensitivity(docs_ws / "README.md", docs_ws) == "workspace"
    assert secret_reason(Action("read", {"path": str(desktop_ws / "src" / "main.py")}), desktop_ws) is None

    # Unconditional secrets are ALWAYS "unconditional_secret", even inside workspace!
    for secret_p in (
        desktop_ws / ".env",
        desktop_ws / ".ssh" / "id_rsa",
        tmp_path / ".ssh" / "id_rsa",
        tmp_path / "Library" / "Keychains" / "login.keychain-db",
        tmp_path / ".netrc",
    ):
        assert is_unconditional_secret_path(secret_p) is True
        assert classify_path_sensitivity(secret_p, desktop_ws) == "unconditional_secret"
        assert secret_reason(Action("read", {"path": str(secret_p)}), desktop_ws) is not None


# ===========================================================================
# 5. H08-S10-01: Exact normalized command+args grant binding & `neverBlanket`
# (Strictly WITHOUT auto `git stash`)
# ===========================================================================


def test_h08_s10_01_exact_normalized_command_args_binding(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    Path(cfg.workspace.root).mkdir(parents=True, exist_ok=True)
    book = SavedApprovals.for_config(cfg)
    mode = ConfirmationReason("режим careful", source="mode")

    a1 = Action("shell", {"command": "  pytest   -q   tests/test_a.py  "})
    a1_same = Action("shell", {"command": "pytest", "args": ["-q", "tests/test_a.py"]})
    a2_diff_arg = Action("shell", {"command": "pytest -q tests/test_b.py"})
    a3_prefix = Action("shell", {"command": "pytest"})

    assert normalize_grant_command("  pytest   -q   tests/test_a.py  ") == "pytest -q tests/test_a.py"
    assert approval_pattern(a1) == ("command", "pytest -q tests/test_a.py")
    assert approval_pattern(a1_same) == ("command", "pytest -q tests/test_a.py")

    assert book.choose("always", a1, mode) == CHOICE_ALWAYS
    # Exact normalized match succeeds
    assert book.match(a1_same) == CHOICE_ALWAYS
    # Different args or bare prefix MUST NOT match
    assert book.match(a2_diff_arg) is None
    assert book.match(a3_prefix) is None


@pytest.mark.parametrize(
    "irreversible_cmd",
    [
        "rm -rf ./tmp",
        "rm --recursive --force ./tmp",
        "rm --force file.txt",
        "git push origin main",
        "git push --force origin feat",
        "git reset --hard HEAD~1",
        "git clean -fd",
        "git clean --force -d",
        "chmod --recursive 777 ./app",
        "terraform destroy",
        "dd if=/dev/zero of=disk.img",
    ],
)
def test_h08_s10_01_never_blanket_refuses_permanent_grants(irreversible_cmd: str, tmp_path: Path) -> None:
    assert is_never_blanket(irreversible_cmd) is True
    assert neverBlanket(irreversible_cmd) is True
    assert never_blanket_reason(irreversible_cmd) is not None

    cfg = make_config(tmp_path)
    Path(cfg.workspace.root).mkdir(parents=True, exist_ok=True)
    book = SavedApprovals.for_config(cfg)
    mode = ConfirmationReason("режим careful", source="mode")

    action = Action("shell", {"command": irreversible_cmd})
    # Trying to save "always" or "allow_session" must be refused and downgraded to CHOICE_ONCE
    assert book.choose("always", action, mode) == CHOICE_ONCE
    assert any(ev.get("event") == EVENT_SAVE_REFUSED for ev in book.events)
    assert book.match(action) is None


# ===========================================================================
# 6. H08-S10-05: Canonical path checking for memory notes & shell inspect vs mutate
# ===========================================================================


def test_h08_s10_05_memory_notes_symlink_escape_protection(tmp_path: Path) -> None:
    notes_root = tmp_path / "notes"
    notes_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    (notes_root / "good.md").write_text("Remember: use pytest -q\n", encoding="utf-8")
    (outside / "secret_outside.md").write_text("TOP_SECRET_OUTSIDE_NOTE\n", encoding="utf-8")

    # Symlink file escaping notes_root
    escape_file = notes_root / "escape.md"
    os.symlink(outside / "secret_outside.md", escape_file)

    # Symlink directory escaping notes_root
    escape_dir = notes_root / "escape_dir"
    os.symlink(outside, escape_dir)

    # Dangling symlink escaping notes_root (tests nearest existing parent + realpath)
    dangling_escape = notes_root / "dangling.md"
    os.symlink(outside / "nonexistent_future.md", dangling_escape)

    store = MemoryNoteStore(notes_root)

    # Legitimate read & search work
    assert "pytest -q" in store.read("good.md")
    hits = store.search("pytest")
    assert len(hits) == 1
    assert hits[0].rel_path == "good.md"

    # Symlink escapes & traversal are blocked on resolve and read
    for bad in ("escape.md", "escape_dir/secret_outside.md", "dangling.md", "../outside/secret_outside.md"):
        with pytest.raises(MemoryError):
            resolve_memory_note_path(notes_root, bad)
        with pytest.raises(MemoryError):
            read_memory_note(notes_root, bad)

    # Search MUST NOT leak content from symlinked files or symlinked directories outside notes_root
    leaked = search_memory_notes(notes_root, "TOP_SECRET_OUTSIDE_NOTE")
    assert leaked == ()

    # Search with escaping subdir raises MemoryError
    with pytest.raises(MemoryError):
        search_memory_notes(notes_root, "TOP_SECRET", subdir="escape_dir")

    # Non-existent nested path under symlinked parent resolves canonically outside root
    assert is_path_within(notes_root / "escape_dir" / "new_subdir" / "leaf.md", notes_root) is False
    assert canonicalize_path(notes_root / "escape_dir" / "new_subdir" / "leaf.md") == (
        outside.resolve() / "new_subdir" / "leaf.md"
    )


@pytest.mark.parametrize(
    "inspect_cmd",
    [
        "ls -la src/",
        "pwd",
        "cat README.md",
        "git status",
        "git log --oneline -n 10 | head -n 5",
        "grep -rn TODO src/ | wc -l",
        "find src -name '*.py'",
    ],
)
def test_h08_s10_05_shell_inspect_allowed(inspect_cmd: str) -> None:
    res = classify_shell_access(inspect_cmd)
    assert res.mode == SHELL_ACCESS_INSPECT
    assert res.is_inspect is True
    assert is_read_only_shell_inspect(inspect_cmd) is True


@pytest.mark.parametrize(
    "mutate_cmd",
    [
        "echo hi > out.txt",
        "echo hi >> out.txt",
        "ls -la; rm -rf tmp",
        "ls -la && touch a.txt",
        "ls -la || echo fallback",
        "echo $(whoami)",
        "echo `id`",
        "(ls -la)",
        "sed -i 's/a/b/g' file.txt",
        "find . -name '*.tmp' -delete",
        "git commit -m 'msg'",
        "git branch -D old",
        "cat .env",
        "rm file.txt",
        "python3 -c 'print(1)'",
    ],
)
def test_h08_s10_05_shell_mutate_classified(mutate_cmd: str) -> None:
    res = classify_shell_access(mutate_cmd)
    assert res.mode == SHELL_ACCESS_MUTATE
    assert res.is_mutate is True
    assert is_read_only_shell_inspect(mutate_cmd) is False
