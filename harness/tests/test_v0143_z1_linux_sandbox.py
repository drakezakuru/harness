"""Deterministic tests for Wave 1 Zone Z1-LINUX-SANDBOX (Sqwidix 0.1.4.3).

Covers all 5 items without requiring root or bwrap installed:
1. H08-S04-06: Transient systemd user scope launcher (`build_systemd_scope_argv`,
   `is_systemd_user_available`, optional wiring in `execution.py` and `verification.py`).
2. H08-S08-10: Pure-stdlib BPF seccomp filter (`seccomp_bpf.py`) with `no_network`
   and `private_loopback` profiles, x86_64/aarch64 syscall tables, `--check` self-test,
   and fail-closed exit code 126.
3. H08-S09-02: `bwrap` `privateLoopback` mode, credential masking (`--ro-bind /dev/null`),
   `/etc/resolv.conf` symlink target directory bind for `--tmpfs /run`, and seccomp pairing.
4. H08-S09-03: Read-only `git-common-dir` mounting (`resolve_git_dirs` including worktrees)
   and CoW overlay mode with mandatory pre-commit `OverlayChangePreview` (`D`/`R` gate).
5. H08-S10-13: Fail-closed `ExecSandboxRunner` (`SandboxUnavailable`) with `unshare`+Landlock
   (Linux) / `sandbox-exec` (macOS), real `O_NOFOLLOW` + `(st_dev, st_ino)` + `st_nlink > 1`
   hardlink escape rejection, and optional `VerificationRunner` wiring.
"""

from __future__ import annotations

import errno
import os
import subprocess
import sys
from pathlib import Path

import pytest

from sqwidix import execution as exec_mod
from sqwidix import verification as verify_mod
from sqwidix.linux_sandbox import (
    BwrapConfig,
    ExecSandboxRunner,
    OverlayCommitError,
    SandboxUnavailable,
    build_bwrap_argv,
    build_linux_unshare_landlock_argv,
    build_macos_sandbox_exec_argv,
    build_systemd_scope_argv,
    collect_credential_mask_args,
    commit_overlay_changes,
    inspect_overlay_changes,
    is_landlock_available,
    is_systemd_user_available,
    resolve_git_dirs,
    resolve_resolv_conf_bind_args,
    seccomp_profile_for_bwrap,
    verify_sandbox_root,
)
from sqwidix.seccomp_bpf import (
    AF_INET,
    AF_INET6,
    AF_UNIX,
    AUDIT_ARCH_AARCH64,
    AUDIT_ARCH_X86_64,
    BLOCKED_HIGH_RISK_SYSCALLS,
    SECCOMP_FAIL_CLOSED_EXIT_CODE,
    SECCOMP_RET_ALLOW,
    SECCOMP_RET_ERRNO,
    SECCOMP_RET_KILL_PROCESS,
    SOCK_FILTER_STRUCT,
    SYSCALL_TABLES,
    SeccompError,
    compile_seccomp_bpf,
    evaluate_bpf_program,
    install_seccomp_filter,
    main as seccomp_cli_main,
    self_check_seccomp_filter,
)
from sqwidix.verification import (
    VerificationPolicy,
    VerificationRunner,
    compute_allowlist_sha256,
)


# ===========================================================================
# 1. H08-S04-06: Transient systemd user scope
# ===========================================================================


def test_h08_s04_06_build_systemd_scope_argv() -> None:
    argv = build_systemd_scope_argv(
        ["pytest", "-q"],
        unit_name="sqwidix-verify-1",
        description="Sqwidix verification",
        slice_name="sqwidix.slice",
        extra_properties={"MemoryMax": "1G"},
    )
    assert argv[:7] == [
        "systemd-run",
        "--user",
        "--scope",
        "-p",
        "KillMode=control-group",
        "-p",
        "CollectMode=inactive-or-failed",
    ]
    assert "--unit" in argv and "sqwidix-verify-1" in argv
    assert "--description" in argv and "Sqwidix verification" in argv
    assert "--slice" in argv and "sqwidix.slice" in argv
    assert "MemoryMax=1G" in argv
    sep_idx = argv.index("--")
    assert argv[sep_idx + 1 :] == ["pytest", "-q"]

    with pytest.raises(ValueError):
        build_systemd_scope_argv([])


def test_h08_s04_06_is_systemd_user_available(tmp_path: Path) -> None:
    # Non-Linux always False
    assert is_systemd_user_available(platform_name="darwin", which=lambda _: "/usr/bin/systemd-run") is False
    # Missing binary -> False
    assert is_systemd_user_available(platform_name="linux", which=lambda _: None) is False

    # Present XDG_RUNTIME_DIR/systemd directory -> True
    rt = tmp_path / "run_user"
    (rt / "systemd").mkdir(parents=True)
    assert (
        is_systemd_user_available(
            platform_name="linux",
            which=lambda _: "/usr/bin/systemd-run",
            env={"XDG_RUNTIME_DIR": str(rt)},
        )
        is True
    )

    # Missing systemd dir -> False
    empty_rt = tmp_path / "empty_rt"
    empty_rt.mkdir()
    assert (
        is_systemd_user_available(
            platform_name="linux",
            which=lambda _: "/usr/bin/systemd-run",
            env={"XDG_RUNTIME_DIR": str(empty_rt)},
        )
        is False
    )

    # Custom runner probe
    ok_runner = lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout="systemd 255", stderr="")
    fail_runner = lambda cmd: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="err")
    assert (
        is_systemd_user_available(
            platform_name="linux",
            which=lambda _: "/usr/bin/systemd-run",
            runner=ok_runner,
        )
        is True
    )
    assert (
        is_systemd_user_available(
            platform_name="linux",
            which=lambda _: "/usr/bin/systemd-run",
            runner=fail_runner,
        )
        is False
    )


def test_h08_s04_06_execution_and_verification_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured_argvs: list[list[str]] = []

    class _FakePopen:
        def __init__(self, cmd, **kwargs):
            captured_argvs.append(list(cmd))
            self.args = list(cmd)
            self.pid = 99999
            self.returncode = 0
            self.stdout = None
            self.stderr = None

        def communicate(self, input=None, timeout=None):
            return "ok\n", ""

        def poll(self):
            return 0

    monkeypatch.setattr(exec_mod, "is_systemd_user_available", lambda: True)
    monkeypatch.setattr(exec_mod.subprocess, "Popen", _FakePopen)

    cp = exec_mod.run_bounded(
        ["echo", "hello"],
        timeout=5.0,
        use_systemd_scope=True,
        systemd_unit_name="sqwidix-test-unit",
    )
    assert cp.returncode == 0
    assert captured_argvs[-1][:7] == [
        "systemd-run",
        "--user",
        "--scope",
        "-p",
        "KillMode=control-group",
        "-p",
        "CollectMode=inactive-or-failed",
    ]
    assert captured_argvs[-1][-2:] == ["echo", "hello"]

    # VerificationRunner optional systemd scope wiring
    monkeypatch.setattr(verify_mod, "is_systemd_user_available", lambda: True)
    monkeypatch.setattr(verify_mod.subprocess, "Popen", _FakePopen)
    allowlist = {"unit": (sys.executable, "-c", "print('ok')")}
    sha = compute_allowlist_sha256(allowlist)
    runner = VerificationRunner(
        tmp_path,
        VerificationPolicy(allowlist=allowlist, allowlist_sha256=sha),
        artifacts_dir=tmp_path / "artifacts",
        trusted_sha256=sha,
        use_systemd_scope=True,
    )
    outcome = runner.run("unit")
    assert outcome.status == "pass"
    assert captured_argvs[-1][:3] == ["systemd-run", "--user", "--scope"]


# ===========================================================================
# 2. H08-S08-10: Pure-stdlib BPF seccomp filter
# ===========================================================================


@pytest.mark.parametrize("arch,audit_arch", [("x86_64", AUDIT_ARCH_X86_64), ("aarch64", AUDIT_ARCH_AARCH64)])
def test_h08_s08_10_seccomp_no_network_profile(arch: str, audit_arch: int) -> None:
    prog = compile_seccomp_bpf("no_network", arch=arch)
    raw = prog.to_bytes()
    assert len(raw) == len(prog.instructions) * SOCK_FILTER_STRUCT.size
    fprog, _arr = prog.to_sock_fprog()
    assert fprog.len == len(prog.instructions)

    table = SYSCALL_TABLES[arch]
    expected_deny = SECCOMP_RET_ERRNO | errno.EPERM

    # AF_UNIX allowed; AF_INET and AF_INET6 blocked
    assert evaluate_bpf_program(prog, arch=audit_arch, nr=table["socket"], args=(AF_UNIX,)) == SECCOMP_RET_ALLOW
    assert evaluate_bpf_program(prog, arch=audit_arch, nr=table["socket"], args=(AF_INET,)) == expected_deny
    assert evaluate_bpf_program(prog, arch=audit_arch, nr=table["socket"], args=(AF_INET6,)) == expected_deny
    assert evaluate_bpf_program(prog, arch=audit_arch, nr=table["socketpair"], args=(AF_UNIX,)) == SECCOMP_RET_ALLOW
    assert evaluate_bpf_program(prog, arch=audit_arch, nr=table["socketpair"], args=(AF_INET,)) == expected_deny

    # High-risk syscalls blocked
    for name in BLOCKED_HIGH_RISK_SYSCALLS:
        assert evaluate_bpf_program(prog, arch=audit_arch, nr=table[name]) == expected_deny

    # Ordinary syscalls allowed; wrong architecture killed
    assert evaluate_bpf_program(prog, arch=audit_arch, nr=table["read"]) == SECCOMP_RET_ALLOW
    assert evaluate_bpf_program(prog, arch=0x40000003, nr=table["read"]) == SECCOMP_RET_KILL_PROCESS


@pytest.mark.parametrize("arch,audit_arch", [("x86_64", AUDIT_ARCH_X86_64), ("aarch64", AUDIT_ARCH_AARCH64)])
def test_h08_s08_10_seccomp_private_loopback_profile(arch: str, audit_arch: int) -> None:
    prog = compile_seccomp_bpf("private_loopback", arch=arch)
    table = SYSCALL_TABLES[arch]
    expected_deny = SECCOMP_RET_ERRNO | errno.EPERM

    # AF_INET & AF_INET6 allowed; AF_UNIX and io_uring_setup blocked
    assert evaluate_bpf_program(prog, arch=audit_arch, nr=table["socket"], args=(AF_INET,)) == SECCOMP_RET_ALLOW
    assert evaluate_bpf_program(prog, arch=audit_arch, nr=table["socket"], args=(AF_INET6,)) == SECCOMP_RET_ALLOW
    assert evaluate_bpf_program(prog, arch=audit_arch, nr=table["socket"], args=(AF_UNIX,)) == expected_deny
    assert evaluate_bpf_program(prog, arch=audit_arch, nr=table["io_uring_setup"]) == expected_deny


def test_h08_s08_10_self_check_and_fail_closed_126() -> None:
    assert SECCOMP_FAIL_CLOSED_EXIT_CODE == 126

    for prof in ("no_network", "private_loopback"):
        for arch in ("x86_64", "aarch64"):
            res = self_check_seccomp_filter(prof, arch=arch)
            assert res.ok is True
            assert res.exit_code == 0
            assert res.errors == ()
            assert len(res.cases) >= 10

    bad = self_check_seccomp_filter("unknown_profile", arch="x86_64")
    assert bad.ok is False
    assert bad.exit_code == 126

    bad_arch = self_check_seccomp_filter("no_network", arch="mips64")
    assert bad_arch.ok is False
    assert bad_arch.exit_code == 126

    # install_seccomp_filter strict fail-closed raises SeccompError with exit_code=126
    with pytest.raises(SeccompError) as exc_info:
        install_seccomp_filter("no_network", arch="x86_64", strict=True, prctl_fn=lambda *_: (-1, errno.EINVAL))
    assert exc_info.value.exit_code == 126

    # Non-strict returns None on prctl failure
    assert install_seccomp_filter("no_network", arch="x86_64", strict=False, prctl_fn=lambda *_: (-1, errno.EINVAL)) is None

    # Mocked successful prctl installs filter
    calls: list[tuple[int, int, int]] = []

    def _ok_prctl(opt: int, a2: int, a3: int) -> tuple[int, int]:
        calls.append((opt, a2, a3))
        return 0, 0

    installed = install_seccomp_filter("no_network", arch="x86_64", strict=True, prctl_fn=_ok_prctl)
    assert installed is not None
    assert len(calls) == 2

    # CLI --check entrypoint
    assert seccomp_cli_main(["--check", "--profile", "no_network", "--arch", "x86_64"]) == 0
    assert seccomp_cli_main(["--check", "--profile", "private_loopback", "--arch", "aarch64"]) == 0
    assert seccomp_cli_main(["--check", "--profile", "invalid_prof", "--arch", "x86_64"]) == 126


# ===========================================================================
# 3. H08-S09-02: bwrap privateLoopback, credential masking, resolv.conf
# ===========================================================================


def test_h08_s09_02_bwrap_private_loopback_credentials_and_resolv(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / ".env").write_text("APP_ENV=test\n", encoding="utf-8")

    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_ed25519").write_text("dummy-key-placeholder\n", encoding="utf-8")
    (home / ".netrc").write_text("machine example.com\n", encoding="utf-8")
    (home / ".aws").mkdir(parents=True)
    (home / ".aws" / "credentials").write_text("[default]\n", encoding="utf-8")
    (home / ".git-credentials").write_text("https://user:pass@example.com\n", encoding="utf-8")

    # Simulate /etc/resolv.conf -> /run/systemd/resolve/stub-resolv.conf symlink
    fake_etc = tmp_path / "etc"
    fake_etc.mkdir()
    fake_resolv = fake_etc / "resolv.conf"
    os.symlink("/run/systemd/resolve/stub-resolv.conf", fake_resolv)

    bind_args = resolve_resolv_conf_bind_args(fake_resolv)
    assert bind_args == ["--ro-bind", "/run/systemd/resolve", "/run/systemd/resolve"]

    cfg = BwrapConfig(
        workspace=ws,
        private_loopback=True,
        home=home,
        resolv_conf=fake_resolv,
        seccomp_fd=9,
    )
    assert cfg.privateLoopback is True
    assert seccomp_profile_for_bwrap(cfg) == "private_loopback"
    assert seccomp_profile_for_bwrap(BwrapConfig(workspace=ws, private_loopback=False)) == "no_network"

    argv = build_bwrap_argv(["python3", "-m", "pytest"], cfg)
    assert "--unshare-net" in argv
    assert "--seccomp" in argv
    assert argv[argv.index("--seccomp") + 1] == "9"

    # --tmpfs /run must precede the resolved resolv.conf target dir ro-bind
    tmpfs_run_idx = argv.index("--tmpfs")
    assert argv[tmpfs_run_idx + 1] == "/run"
    assert argv[tmpfs_run_idx + 2 : tmpfs_run_idx + 5] == [
        "--ro-bind",
        "/run/systemd/resolve",
        "/run/systemd/resolve",
    ]

    # Credential masking checks
    mask_args = collect_credential_mask_args(ws, home=home)
    for cred_file in (
        str(home / ".netrc"),
        str(home / ".aws" / "credentials"),
        str(home / ".git-credentials"),
        str(ws / ".env"),
    ):
        idx = mask_args.index(cred_file)
        assert mask_args[idx - 2 : idx + 1] == ["--ro-bind", "/dev/null", cred_file]
    ssh_idx = mask_args.index(str(home / ".ssh"))
    assert mask_args[ssh_idx - 1 : ssh_idx + 1] == ["--tmpfs", str(home / ".ssh")]


# ===========================================================================
# 4. H08-S09-03: Read-only git-common-dir & CoW overlay preview/commit
# ===========================================================================


def test_h08_s09_03_resolve_git_dirs_and_bwrap_ro_bind(tmp_path: Path) -> None:
    # Standard repo
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    info = resolve_git_dirs(repo)
    assert info is not None
    assert info.is_worktree is False
    assert info.git_common_dir == (repo / ".git").resolve()

    # Worktree repo with .git pointer file and commondir
    main_git = tmp_path / "main_repo" / ".git"
    wt_gitdir = main_git / "worktrees" / "wt1"
    wt_gitdir.mkdir(parents=True)
    (wt_gitdir / "commondir").write_text("../..\n", encoding="utf-8")

    wt = tmp_path / "wt1"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {wt_gitdir}\n", encoding="utf-8")

    wt_info = resolve_git_dirs(wt)
    assert wt_info is not None
    assert wt_info.is_worktree is True
    assert wt_info.git_dir == wt_gitdir.resolve()
    assert wt_info.git_common_dir == main_git.resolve()
    assert main_git.resolve() in wt_info.readonly_paths

    cfg = BwrapConfig(workspace=wt, git_read_only=True, mask_credentials=False)
    argv = build_bwrap_argv(["pytest"], cfg)
    bind_ws_idx = argv.index("--bind")
    common_str = str(main_git.resolve())
    ro_indices = [i for i, tok in enumerate(argv) if tok == "--ro-bind" and argv[i + 1] == common_str]
    assert ro_indices and ro_indices[0] > bind_ws_idx


def test_h08_s09_03_cow_overlay_argv_preview_and_commit_gate(tmp_path: Path) -> None:
    lower = tmp_path / "lower"
    upper = tmp_path / "upper"
    work = tmp_path / "work"
    lower.mkdir()
    upper.mkdir()
    work.mkdir()

    # Build bwrap CoW overlay argv
    cfg = BwrapConfig(
        workspace=lower,
        overlay_upper=upper,
        overlay_work=work,
        mask_credentials=False,
    )
    argv = build_bwrap_argv(["make", "test"], cfg)
    assert "--overlay-src" in argv
    assert "--overlay" in argv
    ov_idx = argv.index("--overlay")
    assert argv[ov_idx + 1 : ov_idx + 4] == [str(upper), str(work), str(lower.resolve())]

    # Seed lower directory
    (lower / "keep.txt").write_text("v1\n", encoding="utf-8")
    (lower / "delete_me.txt").write_text("bye\n", encoding="utf-8")
    (lower / "replace_dir").mkdir()
    (lower / "replace_dir" / "old.txt").write_text("old\n", encoding="utf-8")

    # Seed upper directory changes:
    # A: added.txt
    # M: keep.txt
    # D: .wh.delete_me.txt
    # R: replace_dir (opaque directory marker .wh..wh..opq + new.txt)
    (upper / "added.txt").write_text("new\n", encoding="utf-8")
    (upper / "keep.txt").write_text("v2\n", encoding="utf-8")
    (upper / ".wh.delete_me.txt").write_text("", encoding="utf-8")
    (upper / "replace_dir").mkdir()
    (upper / "replace_dir" / ".wh..wh..opq").write_text("", encoding="utf-8")
    (upper / "replace_dir" / "new.txt").write_text("fresh\n", encoding="utf-8")

    preview = inspect_overlay_changes(lower, upper)
    assert "added.txt" in preview.additions
    assert "keep.txt" in preview.modifications
    assert preview.deletions == ("delete_me.txt",)
    assert preview.replacements == ("replace_dir",)
    assert preview.has_destructive_changes is True
    summary = preview.format_summary()
    assert "D delete_me.txt" in summary
    assert "R replace_dir" in summary

    # Commit MUST fail closed if D/R are unacknowledged
    with pytest.raises(OverlayCommitError) as exc_info:
        commit_overlay_changes(preview)
    assert "delete_me.txt" in str(exc_info.value)
    assert "replace_dir" in str(exc_info.value)
    # Lower dir must be untouched after refused commit
    assert (lower / "delete_me.txt").exists()
    assert (lower / "keep.txt").read_text(encoding="utf-8") == "v1\n"

    # Acknowledging only deletions still refuses because replacement is unacknowledged
    with pytest.raises(OverlayCommitError):
        commit_overlay_changes(preview, acknowledge_deletions=True)

    # Acknowledging both D and R commits cleanly
    applied = commit_overlay_changes(preview, acknowledge_deletions=True, acknowledge_replacements=True)
    assert "delete_me.txt" in applied
    assert "replace_dir" in applied
    assert not (lower / "delete_me.txt").exists()
    assert (lower / "added.txt").read_text(encoding="utf-8") == "new\n"
    assert (lower / "keep.txt").read_text(encoding="utf-8") == "v2\n"
    assert not (lower / "replace_dir" / "old.txt").exists()
    assert (lower / "replace_dir" / "new.txt").read_text(encoding="utf-8") == "fresh\n"


# ===========================================================================
# 5. H08-S10-13: Fail-closed exec_sandbox runner
# ===========================================================================


def test_h08_s10_13_verify_sandbox_root_nofollow_identity_and_hardlinks(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text("ok\n", encoding="utf-8")
    (root / "sub").mkdir()
    (root / "sub" / "b.txt").write_text("ok2\n", encoding="utf-8")

    ident = verify_sandbox_root(root)
    st = os.stat(root)
    assert ident.st_dev == st.st_dev
    assert ident.st_ino == st.st_ino
    assert ident.checked_files == 2

    # Symlink root must be rejected (O_NOFOLLOW)
    symlink_root = tmp_path / "symlink_root"
    os.symlink(root, symlink_root)
    with pytest.raises(SandboxUnavailable):
        verify_sandbox_root(symlink_root)

    # Missing root must be rejected
    with pytest.raises(SandboxUnavailable):
        verify_sandbox_root(tmp_path / "missing_root")

    # Hardlink escape (st_nlink > 1) inside sandbox root must be rejected
    outside_secret = tmp_path / "outside.txt"
    outside_secret.write_text("outside-data\n", encoding="utf-8")
    hardlink_path = root / "escaped_hardlink.txt"
    os.link(outside_secret, hardlink_path)
    assert os.lstat(hardlink_path).st_nlink == 2
    with pytest.raises(SandboxUnavailable) as exc_info:
        verify_sandbox_root(root, reject_hardlinks=True)
    assert "hardlink" in str(exc_info.value).lower()


def test_h08_s10_13_exec_sandbox_runner_argv_and_fail_closed(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "file.py").write_text("print(1)\n", encoding="utf-8")

    # Linux unshare + Landlock
    linux_runner = ExecSandboxRunner(
        root,
        platform_name="linux",
        which=lambda name: "/usr/bin/unshare" if name == "unshare" else None,
        landlock_available=True,
    )
    linux_argv = linux_runner.build_argv(["pytest", "-q"])
    assert linux_argv[:7] == ["/usr/bin/unshare", "--user", "--map-root-user", "--mount", "--pid", "--fork", "--net"]
    assert linux_argv[-2:] == ["pytest", "-q"]

    # Linux fail-closed when Landlock unavailable
    no_landlock = ExecSandboxRunner(
        root,
        platform_name="linux",
        which=lambda name: "/usr/bin/unshare" if name == "unshare" else None,
        landlock_available=False,
    )
    with pytest.raises(SandboxUnavailable):
        no_landlock.build_argv(["pytest"])

    # Linux fail-closed when unshare missing
    no_unshare = ExecSandboxRunner(
        root,
        platform_name="linux",
        which=lambda _: None,
        landlock_available=True,
    )
    with pytest.raises(SandboxUnavailable):
        no_unshare.build_argv(["pytest"])

    # macOS sandbox-exec
    mac_runner = ExecSandboxRunner(
        root,
        platform_name="darwin",
        which=lambda name: "/usr/bin/sandbox-exec" if name == "sandbox-exec" else None,
    )
    mac_argv = mac_runner.build_argv(["pytest", "-q"])
    assert mac_argv[0] == "/usr/bin/sandbox-exec"
    assert mac_argv[1] == "-p"
    assert "(deny default)" in mac_argv[2]
    assert str(root) in mac_argv[2]
    assert mac_argv[-2:] == ["pytest", "-q"]

    # macOS fail-closed when sandbox-exec missing
    no_sb_exec = ExecSandboxRunner(root, platform_name="darwin", which=lambda _: None)
    with pytest.raises(SandboxUnavailable):
        no_sb_exec.build_argv(["pytest"])

    # Unsupported platform fail-closed
    win_runner = ExecSandboxRunner(root, platform_name="win32")
    with pytest.raises(SandboxUnavailable):
        win_runner.build_argv(["pytest"])

    # Helper builders & is_landlock_available
    lsm_file = tmp_path / "lsm"
    lsm_file.write_text("capability,yama,landlock,apparmor\n", encoding="utf-8")
    assert is_landlock_available(lsm_path=lsm_file) is True
    lsm_file.write_text("capability,yama\n", encoding="utf-8")
    assert is_landlock_available(lsm_path=lsm_file) is False

    assert "--net" not in build_linux_unshare_landlock_argv(["echo", "1"], root=root, allow_network=True)
    assert "(allow network*)" in build_macos_sandbox_exec_argv(["echo", "1"], root=root, allow_network=True)[2]


def test_h08_s10_13_verification_runner_fail_closed_wiring(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    allowlist = {"check": (sys.executable, "-c", "print('ok')")}
    sha = compute_allowlist_sha256(allowlist)

    # Fail-closed: VerificationRunner MUST raise SandboxUnavailable instead of downgrading
    broken_sandbox = ExecSandboxRunner(
        ws,
        platform_name="linux",
        which=lambda _: None,
        landlock_available=False,
    )
    vrunner = VerificationRunner(
        ws,
        VerificationPolicy(allowlist=allowlist, allowlist_sha256=sha),
        artifacts_dir=tmp_path / "artifacts",
        trusted_sha256=sha,
        exec_sandbox=broken_sandbox,
    )
    with pytest.raises(SandboxUnavailable):
        vrunner.run("check")
