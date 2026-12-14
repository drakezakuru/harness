# SPDX-License-Identifier: MIT
"""Comprehensive tests for Wave 1 Zone Z3-CRON-LOCKS (0.1.4.1).

Covers:
1. H08-S02-04: PID + /proc/<pid>/stat field 22 (owner_started_at) in handoff & cron_store.
2. H08-S08-09: Bounded single-window catch_up + explicit block on import/sync/profile-switch.
3. H08-S09-07: Preflight check-script exit codes (0/1/2+/timeout) + bounded ETXTBSY retry.
4. H08-S10-06: execution_id/executionId lease fencing (claim-lost), startup recovery, paused refusal.
5. H08-S10-09: Hard refusal of outbound mutations (incl. wrappers), local branch isolation, realpath/XDG pinning.
"""

from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from sqwidix.cron_runner import (
    CronOutboundMutationError,
    build_pinned_cron_env,
    detect_outbound_mutation,
    enforce_unattended_command_policy,
    ensure_local_cron_branch,
    recover_cron_startup,
    run_cron_tick,
    run_preflight_check,
)
from sqwidix.cron_schedule import (
    CronBudget,
    CronSpec,
    CronValidationError,
    due_occurrences,
    is_catch_up_blocked,
    parse_cron_spec,
)
from sqwidix.cron_store import (
    CronClaimLostError,
    CronDeliveryDispatcher,
    CronStore,
    CronSymlinkError,
)
from sqwidix.handoff import HandoffStore, finalize_orphan
from sqwidix.proc_identity import (
    current_process_identity,
    is_pid_reused,
    is_same_process_alive,
    parse_proc_stat_starttime,
    read_process_started_at,
)


def _utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)


def _make_fake_proc_stat(pid: int, comm: str, starttime: int) -> str:
    # Fields 3..21 (19 placeholder fields) + field 22 (starttime) + trailing fields
    mid = ["S"] + ["0"] * 18 + [str(starttime), "12345", "678"]
    return f"{pid} ({comm}) " + " ".join(mid) + "\n"


def _write_fake_proc(proc_root: Path, pid: int, comm: str, starttime: int) -> None:
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "stat").write_text(_make_fake_proc_stat(pid, comm, starttime), encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. H08-S02-04: PID + owner_started_at (/proc/<pid>/stat field 22)
# ---------------------------------------------------------------------------


def test_proc_stat_parser_handles_spaces_and_parens_in_comm(tmp_path: Path) -> None:
    raw = _make_fake_proc_stat(4242, "my (weird) worker (2)", 987654321)
    assert parse_proc_stat_starttime(raw) == 987654321

    assert parse_proc_stat_starttime("") is None
    assert parse_proc_stat_starttime("4242 no_parens S 1 2 3") is None
    assert parse_proc_stat_starttime("4242 (short) S 1 2") is None
    assert parse_proc_stat_starttime(_make_fake_proc_stat(1, "bad", -5)) is None

    fake_proc = tmp_path / "proc"
    _write_fake_proc(fake_proc, 4242, "worker (v1)", 555111)
    assert read_process_started_at(4242, proc_root=fake_proc) == 555111
    assert read_process_started_at(999999, proc_root=fake_proc) is None
    assert read_process_started_at(0, proc_root=fake_proc) is None
    assert read_process_started_at(-1, proc_root=fake_proc) is None

    if sys.platform.startswith("linux"):
        ident = current_process_identity()
        assert ident.pid == os.getpid()
        assert isinstance(ident.owner_started_at, int) and ident.owner_started_at >= 0


def test_proc_identity_non_linux_graceful_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    assert read_process_started_at(os.getpid()) is None
    ident = current_process_identity()
    assert ident.pid == os.getpid()
    assert ident.owner_started_at is None


def test_pid_reuse_detected_for_same_pid_different_started_at(tmp_path: Path) -> None:
    fake_proc = tmp_path / "proc"
    _write_fake_proc(fake_proc, 7777, "python3", 200000)

    # Same PID alive, matching starttime -> still same process
    assert is_same_process_alive(7777, 200000, proc_root=fake_proc, pid_alive_fn=lambda _: True) is True
    assert is_pid_reused(7777, 200000, proc_root=fake_proc, pid_alive_fn=lambda _: True) is False

    # Same PID alive, DIFFERENT starttime -> PID reused!
    assert is_same_process_alive(7777, 100000, proc_root=fake_proc, pid_alive_fn=lambda _: True) is False
    assert is_pid_reused(7777, 100000, proc_root=fake_proc, pid_alive_fn=lambda _: True) is True

    # Dead PID -> not alive, not reused
    assert is_same_process_alive(7777, 200000, proc_root=fake_proc, pid_alive_fn=lambda _: False) is False
    assert is_pid_reused(7777, 200000, proc_root=fake_proc, pid_alive_fn=lambda _: False) is False


def test_handoff_stores_owner_started_at_and_detects_pid_reuse(tmp_path: Path) -> None:
    session_dir = tmp_path / "sess1"
    session_dir.mkdir()
    store = HandoffStore(session_dir)

    with store.claim():
        owner = store.read_lock_owner()
        assert owner is not None
        assert owner["pid"] == os.getpid()
        if sys.platform.startswith("linux"):
            assert isinstance(owner["owner_started_at"], int)
        store.begin("attempt-1")

    marker = store.read_attempt_marker()
    assert marker is not None
    assert marker["pid"] == os.getpid()
    if sys.platform.startswith("linux"):
        assert isinstance(marker["owner_started_at"], int)

    # Simulate PID reuse: rewrite marker with older owner_started_at while PID is alive in fake /proc
    fake_proc = tmp_path / "proc"
    _write_fake_proc(fake_proc, 8888, "new-proc", 999999)
    (session_dir / "handoff-attempt.json").write_text(
        json.dumps(
            {
                "attempt_id": "attempt-reused",
                "agent_id": "root",
                "pid": 8888,
                "owner_started_at": 111111,
                "initial": None,
            }
        ),
        encoding="utf-8",
    )
    assert store.is_attempt_owner_alive(proc_root=fake_proc, pid_alive_fn=lambda _: True) is False
    assert store.can_reclaim_orphan(proc_root=fake_proc, pid_alive_fn=lambda _: True) is True

    # Matching starttime -> NOT reclaimable
    _write_fake_proc(fake_proc, 8888, "orig-proc", 111111)
    assert store.is_attempt_owner_alive(proc_root=fake_proc, pid_alive_fn=lambda _: True) is True
    assert store.can_reclaim_orphan(proc_root=fake_proc, pid_alive_fn=lambda _: True) is False

    # finalize_orphan preserves owner_pid / owner_started_at in receipt evidence
    receipt = finalize_orphan(session_dir, session_id="sess1")
    assert receipt is not None
    assert receipt.evidence["owner_pid"] == 8888
    assert receipt.evidence["owner_started_at"] == 111111


def test_cron_store_claim_pid_reuse_reclamation(tmp_path: Path) -> None:
    fake_proc = tmp_path / "proc"
    _write_fake_proc(fake_proc, os.getpid(), "pytest", 12345)
    store = CronStore(tmp_path / "cron")

    c1 = store.claim_occurrence("j1", "2026-12-14T09:00:00Z", proc_root=fake_proc)
    assert c1.claimed is True
    assert c1.owner_pid == os.getpid()
    assert c1.owner_started_at == 12345
    assert c1.execution_id is not None

    # Same process still alive -> reclaim refused
    r_alive = store.reclaim_orphaned_claim(
        "j1",
        "2026-12-14T09:00:00Z",
        proc_root=fake_proc,
        pid_alive_fn=lambda _: True,
    )
    assert r_alive.claimed is False
    assert r_alive.reason == "owner_alive"

    # Simulate PID reuse: same PID is alive, but /proc/<pid>/stat now has a newer starttime
    _write_fake_proc(fake_proc, os.getpid(), "reused-proc", 67890)
    r_reused = store.reclaim_orphaned_claim(
        "j1",
        "2026-12-14T09:00:00Z",
        proc_root=fake_proc,
        pid_alive_fn=lambda _: True,
    )
    assert r_reused.claimed is True
    assert r_reused.reason == "reclaimed"
    assert r_reused.execution_id is not None and r_reused.execution_id != c1.execution_id
    persisted = store.read_claim("j1", "2026-12-14T09:00:00Z")
    assert persisted is not None
    assert persisted["reclaimed_pid_reused"] is True
    assert persisted["owner_started_at"] == 67890


# ---------------------------------------------------------------------------
# 2. H08-S08-09: Bounded single-window catch_up & blocked on import/sync/profile-switch
# ---------------------------------------------------------------------------


def test_catch_up_bounded_single_latest_window_and_blocked_sources(tmp_path: Path) -> None:
    spec = parse_cron_spec(
        {
            "enabled": True,
            "rrule": "FREQ=DAILY",
            "at": "09:00",
            "tzid": "UTC",
            "budget": {"steps": 2},
            "catch_up": "all",
            "catch_up_window_seconds": 3600,
        },
        zones=frozenset({"UTC"}),
    )
    assert spec.catch_up_window_seconds == 3600
    assert spec.to_dict()["catch_up_window_seconds"] == 3600

    last_run = _utc(2026, 5, 1, 9, 0)
    # 5 days missed, wake at 09:30 on May 6 (within 3600s window) -> ONLY latest May 6 09:00!
    due_in_window = due_occurrences(spec, last_run, _utc(2026, 5, 6, 9, 30))
    assert due_in_window == [_utc(2026, 5, 6, 9, 0)]

    # Wake at 10:30 on May 6 (90m > 3600s window) -> outside window -> []
    due_outside = due_occurrences(spec, last_run, _utc(2026, 5, 6, 10, 30))
    assert due_outside == []

    # Explicit catch_up_window_seconds override on due_occurrences
    unbounded_spec = CronSpec(
        rrule="FREQ=DAILY", tzid="UTC", budget=CronBudget(steps=1), enabled=True, catch_up="latest"
    )
    assert due_occurrences(
        unbounded_spec, last_run, _utc(2026, 5, 6, 9, 45), catch_up_window_seconds=3600
    ) == [_utc(2026, 5, 6, 9, 0)]
    assert (
        due_occurrences(unbounded_spec, last_run, _utc(2026, 5, 6, 11, 0), catch_up_window_seconds=3600)
        == []
    )

    # Blocked on import, sync, profile_switch / profile-switch via source or reason
    for blocked in ("import", "sync", "profile_switch", "profile-switch", "IMPORT", "Profile-Switch"):
        assert is_catch_up_blocked(source=blocked) is True
        assert is_catch_up_blocked(reason=blocked) is True
        assert due_occurrences(spec, last_run, _utc(2026, 5, 6, 9, 10), source=blocked) == []
        assert due_occurrences(spec, last_run, _utc(2026, 5, 6, 9, 10), reason=blocked) == []

    # Invalid catch_up_window_seconds rejected
    with pytest.raises(CronValidationError):
        due_occurrences(spec, last_run, _utc(2026, 5, 6, 9, 10), catch_up_window_seconds=-1)

    # Integration with run_cron_tick
    store = CronStore(tmp_path / "cron")
    store.set_scheduler_enabled(True)
    store.save_job(
        {
            "job_id": "wake-job",
            "enabled": True,
            "rrule": "FREQ=DAILY",
            "timezone": "UTC",
            "at": "09:00",
            "catch_up": "all",
            "catch_up_window_seconds": 1800,
            "steps": 2,
        }
    )
    store.complete_occurrence("wake-job", "2026-05-01T09:00:00Z", "completed")

    calls: list[datetime] = []

    def runner(_job: dict[str, Any], ts: datetime) -> tuple[bool, str]:
        calls.append(ts)
        return True, "ok"

    # Blocked on import/sync/profile_switch -> never runs
    for src in ("import", "sync", "profile-switch"):
        rep = run_cron_tick(store, now_utc=_utc(2026, 5, 6, 9, 10), task_runner=runner, source=src)
        assert rep.executed == ()
    assert calls == []

    # Allowed on normal wake within 1800s window -> runs ONLY latest missed window
    rep_ok = run_cron_tick(store, now_utc=_utc(2026, 5, 6, 9, 10), task_runner=runner, source="wake")
    assert len(rep_ok.executed) == 1
    assert calls == [_utc(2026, 5, 6, 9, 0)]


# ---------------------------------------------------------------------------
# 3. H08-S09-07: Preflight check-script exit codes + ETXTBSY retry
# ---------------------------------------------------------------------------


def _write_exec_script(path: Path, body: str) -> Path:
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    os.chmod(path, 0o700)
    return path


def test_preflight_check_exit_codes_and_zero_budget_on_skip(tmp_path: Path) -> None:
    s_run = _write_exec_script(tmp_path / "check_run.sh", "exit 0")
    s_skip = _write_exec_script(tmp_path / "check_skip.sh", "exit 1")
    s_alert = _write_exec_script(tmp_path / "check_alert.sh", "echo 'disk critical' >&2; exit 2")
    s_timeout = _write_exec_script(tmp_path / "check_slow.sh", "sleep 5; exit 0")

    assert run_preflight_check(s_run).outcome == "run"
    assert run_preflight_check(s_skip).outcome == "skip"

    res_alert = run_preflight_check(s_alert)
    assert res_alert.outcome == "alert"
    assert res_alert.exit_code == 2
    assert res_alert.error is not None and "disk critical" in res_alert.error

    res_to = run_preflight_check(s_timeout, timeout_seconds=0.1)
    assert res_to.outcome == "alert"
    assert res_to.timed_out is True

    # End-to-end via run_cron_tick
    store = CronStore(tmp_path / "cron")
    store.set_scheduler_enabled(True)
    store.save_job(
        {
            "job_id": "j-run",
            "enabled": True,
            "rrule": "FREQ=DAILY",
            "timezone": "UTC",
            "at": "09:00",
            "seconds": 30,
            "steps": 4,
            "check_script": str(s_run),
        }
    )
    store.save_job(
        {
            "job_id": "j-skip",
            "enabled": True,
            "rrule": "FREQ=DAILY",
            "timezone": "UTC",
            "at": "09:00",
            "seconds": 30,
            "steps": 4,
            "check_script": str(s_skip),
        }
    )
    store.save_job(
        {
            "job_id": "j-alert",
            "enabled": True,
            "rrule": "FREQ=DAILY",
            "timezone": "UTC",
            "at": "09:00",
            "seconds": 30,
            "steps": 4,
            "check_script": str(s_alert),
        }
    )

    woken: list[str] = []
    delivered: list[dict[str, Any]] = []
    dispatcher = CronDeliveryDispatcher(store, local_handler=delivered.append)

    def runner(job: dict[str, Any], _ts: datetime) -> tuple[bool, str]:
        woken.append(job["job_id"])
        return True, "ran"

    rep = run_cron_tick(
        store,
        now_utc=_utc(2026, 12, 14, 9, 0, 10),
        dispatcher=dispatcher,
        task_runner=runner,
    )
    # Only j-run woke the model
    assert woken == ["j-run"]
    # j-skip was silently skipped without delivery or spending A20 steps/seconds
    assert rep.skipped_check == (("j-skip", "2026-12-14T09:00:00Z"),)
    skip_hist = store.list_history("j-skip")
    assert len(skip_hist) == 1
    assert skip_hist[0].status == "skipped_check"
    assert skip_hist[0].seconds == 0.0
    assert skip_hist[0].steps == 0
    assert all(d["job_id"] != "j-skip" for d in delivered)
    # j-alert produced an alert without waking model
    assert len(rep.alerts) == 1
    assert rep.alerts[0].job_id == "j-alert"
    assert rep.alerts[0].status == "alert"
    assert any(d["job_id"] == "j-alert" and d["status"] == "alert" for d in delivered)


def test_preflight_check_etxtbsy_bounded_retry(tmp_path: Path) -> None:
    calls = {"n": 0}

    def flaky_run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls["n"] += 1
        if calls["n"] < 3:
            raise OSError(errno.ETXTBSY, "Text file busy")
        return subprocess.CompletedProcess(args=["check"], returncode=0, stdout="ok", stderr="")

    res = run_preflight_check(
        tmp_path / "fresh.sh",
        etxtbsy_retries=4,
        etxtbsy_backoff_seconds=0.001,
        subprocess_run=flaky_run,
    )
    assert res.outcome == "run"
    assert res.exit_code == 0
    assert res.attempts == 3

    # Exhausting retries yields alert cleanly
    def always_busy(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError(errno.ETXTBSY, "Text file busy")

    res_fail = run_preflight_check(
        tmp_path / "fresh.sh",
        etxtbsy_retries=2,
        etxtbsy_backoff_seconds=0.001,
        subprocess_run=always_busy,
    )
    assert res_fail.outcome == "alert"
    assert res_fail.attempts == 3


# ---------------------------------------------------------------------------
# 4. H08-S10-06: executionId lease fencing, startup recovery, paused refusal
# ---------------------------------------------------------------------------


def test_lease_fencing_execution_id_claim_lost(tmp_path: Path) -> None:
    fake_proc = tmp_path / "proc"
    _write_fake_proc(fake_proc, os.getpid(), "worker1", 1000)
    store = CronStore(tmp_path / "cron")

    c1 = store.claim_occurrence("fenced", "2026-12-14T09:00:00Z", proc_root=fake_proc)
    assert c1.claimed is True
    assert c1.execution_id is not None
    assert c1.executionId == c1.execution_id

    # Valid token can renew and update
    renewed = store.renew_claim("fenced", "2026-12-14T09:00:00Z", c1.execution_id, lease_seconds=60)
    assert renewed["lease_expires_at_utc"] is not None
    updated = store.update_claim("fenced", "2026-12-14T09:00:00Z", c1.execution_id, progress="step-1")
    assert updated["progress"] == "step-1"

    # Reclaim after simulated death/PID-reuse issues a new execution_id
    _write_fake_proc(fake_proc, os.getpid(), "worker2", 2000)
    c2 = store.reclaim_orphaned_claim(
        "fenced",
        "2026-12-14T09:00:00Z",
        proc_root=fake_proc,
        pid_alive_fn=lambda _: True,
    )
    assert c2.claimed is True
    assert c2.execution_id is not None and c2.execution_id != c1.execution_id

    # Stale token fails with CronClaimLostError ("claim-lost") on renew, update, AND complete
    with pytest.raises(CronClaimLostError, match="claim-lost") as exc1:
        store.renew_claim("fenced", "2026-12-14T09:00:00Z", c1.execution_id)
    assert exc1.value.reason == "claim-lost"

    with pytest.raises(CronClaimLostError, match="claim-lost"):
        store.update_claim("fenced", "2026-12-14T09:00:00Z", c1.execution_id, progress="stale")

    with pytest.raises(CronClaimLostError, match="claim-lost"):
        store.complete_occurrence(
            "fenced",
            "2026-12-14T09:00:00Z",
            "completed",
            summary="fake success",
            execution_id=c1.execution_id,
        )
    # No fake completion was written to history
    assert store.list_history("fenced") == []

    # Current owner can still complete cleanly
    entry = store.complete_occurrence(
        "fenced",
        "2026-12-14T09:00:00Z",
        "completed",
        summary="real success",
        execution_id=c2.execution_id,
    )
    assert entry.status == "completed"


def test_startup_recovery_transitions_running_to_recovered_without_fake_success(tmp_path: Path) -> None:
    fake_proc = tmp_path / "proc"
    _write_fake_proc(fake_proc, os.getpid(), "dead-worker", 100)
    store = CronStore(tmp_path / "cron")

    c1 = store.claim_occurrence("orphan-job", "2026-12-14T09:00:00Z", proc_root=fake_proc)
    assert c1.claimed is True and c1.execution_id is not None

    # While owner is still alive, recovery does NOT touch it
    assert recover_cron_startup(store, proc_root=fake_proc, pid_alive_fn=lambda _: True) == []

    # Simulate owner death -> startup recovery transitions running -> recovered
    recovered = recover_cron_startup(store, proc_root=fake_proc, pid_alive_fn=lambda _: False)
    assert len(recovered) == 1
    assert recovered[0].job_id == "orphan-job"
    assert recovered[0].status == "recovered"
    assert recovered[0].status != "completed"
    assert recovered[0].error == "interrupted_recovered"

    claim_data = store.read_claim("orphan-job", "2026-12-14T09:00:00Z")
    assert claim_data is not None
    assert claim_data["status"] == "recovered"
    assert claim_data["execution_id"] is None

    # Zombie worker with old execution_id gets claim-lost
    with pytest.raises(CronClaimLostError, match="claim-lost"):
        store.complete_occurrence(
            "orphan-job",
            "2026-12-14T09:00:00Z",
            "completed",
            execution_id=c1.execution_id,
        )


def test_paused_job_cannot_silently_execute_without_explicit_resume(tmp_path: Path) -> None:
    store = CronStore(tmp_path / "cron")
    store.set_scheduler_enabled(True)
    store.save_job(
        {
            "job_id": "pause-me",
            "enabled": True,
            "rrule": "FREQ=DAILY",
            "timezone": "UTC",
            "at": "09:00",
            "steps": 2,
        }
    )

    paused_job = store.pause_job("pause-me")
    assert paused_job.paused is True

    # Re-enabling does NOT silently unpause
    still_paused = store.set_job_enabled("pause-me", True)
    assert still_paused.paused is True

    # Direct claim is refused
    claim = store.claim_occurrence("pause-me", "2026-12-14T09:00:00Z")
    assert claim.claimed is False
    assert claim.reason == "job_paused"

    # Tick (even with respect_scheduler_flag=False) refuses paused job
    called: list[str] = []

    def runner(job: dict[str, Any], _ts: datetime) -> tuple[bool, str]:
        called.append(job["job_id"])
        return True, "ran"

    rep = run_cron_tick(
        store,
        now_utc=_utc(2026, 12, 14, 9, 0, 10),
        task_runner=runner,
        respect_scheduler_flag=False,
    )
    assert rep.executed == ()
    assert rep.skipped_paused == ("pause-me",)
    assert called == []

    # Explicit resume allows execution
    resumed = store.resume_job("pause-me")
    assert resumed.paused is False

    rep2 = run_cron_tick(store, now_utc=_utc(2026, 12, 14, 9, 0, 10), task_runner=runner)
    assert len(rep2.executed) == 1
    assert rep2.executed[0].status == "completed"
    assert called == ["pause-me"]


# ---------------------------------------------------------------------------
# 5. H08-S10-09: Outbound mutation refusal, local branch isolation, realpath/XDG
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cmd", "expected_prefix"),
    [
        ("git push", "refused:git_push"),
        ("git push origin main", "refused:git_push"),
        ("git -C /tmp/repo push --force", "refused:git_push"),
        ("env FOO=1 /usr/bin/git -C /tmp/repo -c user.name=bot push", "refused:git_push"),
        ("sh -c 'git status && git push origin HEAD'", "refused:git_push"),
        ("bash -lc \"echo hi; git -C /repo push\"", "refused:git_push"),
        ("echo $(git push)", "refused:git_push"),
        ("gh api repos/org/repo/issues -X POST", "refused:gh_api"),
        ("env -i PATH=/usr/bin gh api /user", "refused:gh_api"),
        ("gh pr create --title x --body y", "refused:gh_write"),
        ("gh issue comment 1 --body hi", "refused:gh_write"),
        ("gh release create v1.0.0", "refused:gh_write"),
        ("bash -c 'gh pr merge 42 --squash'", "refused:gh_write"),
        ("npm publish", "refused:package_publish"),
        ("env NODE_ENV=prod npm --prefix ./pkg publish", "refused:package_publish"),
        ("pnpm publish --no-git-checks", "refused:package_publish"),
        ("yarn npm publish", "refused:package_publish"),
        ("twine upload dist/*", "refused:package_publish"),
        ("python3 -m twine upload dist/*", "refused:package_publish"),
        ("cargo publish --allow-dirty", "refused:package_publish"),
        ("poetry publish", "refused:package_publish"),
        ("timeout 60 sh -c 'cargo test && cargo publish'", "refused:package_publish"),
        (["env", "A=1", "bash", "-c", "poetry publish"], "refused:package_publish"),
    ],
)
def test_outbound_mutating_commands_hard_refused(cmd: str | list[str], expected_prefix: str) -> None:
    reason = detect_outbound_mutation(cmd)
    assert reason == expected_prefix
    with pytest.raises(CronOutboundMutationError) as exc_info:
        enforce_unattended_command_policy(cmd)
    assert exc_info.value.reason == expected_prefix


@pytest.mark.parametrize(
    "cmd",
    [
        "git status",
        "git -C /tmp/repo diff --stat",
        "git commit -m 'local snapshot'",
        "gh pr list",
        "gh pr view 123",
        "gh issue list --state open",
        "gh repo view",
        "npm test",
        "cargo test",
        "poetry run pytest -q",
        "sh -c 'git status && pytest -q'",
    ],
)
def test_safe_local_and_readonly_commands_allowed(cmd: str) -> None:
    assert detect_outbound_mutation(cmd) is None
    enforce_unattended_command_policy(cmd)


def test_unattended_tick_refuses_outbound_command_and_pins_branch_realpath_xdg(tmp_path: Path) -> None:
    # Create a real git repo + symlink to it to verify realpath pinning & local branch isolation
    real_repo = tmp_path / "real_repo"
    real_repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(real_repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(real_repo), "config", "user.email", "cron@example.com"], check=True)
    subprocess.run(["git", "-C", str(real_repo), "config", "user.name", "Cron Bot"], check=True)
    (real_repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(real_repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(real_repo), "commit", "-m", "init"], check=True, capture_output=True)

    sym_repo = tmp_path / "link_repo"
    sym_repo.symlink_to(real_repo)

    store = CronStore(tmp_path / "cron_state")
    store.set_scheduler_enabled(True)

    # Pin realpath & XDG_* env vars
    pinned = build_pinned_cron_env(sym_repo, store.state_dir, base_env={"PATH": "/usr/bin"})
    assert pinned["PWD"] == os.path.realpath(str(real_repo))
    assert pinned["SQWIDIX_CRON_WORKSPACE"] == os.path.realpath(str(real_repo))
    assert pinned["SQWIDIX_CRON_STATE_DIR"] == os.path.realpath(str(store.state_dir))
    for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        p = Path(pinned[key])
        assert p.is_dir()
        assert str(p).startswith(os.path.realpath(str(store.state_dir)))
        assert stat.S_IMODE(p.stat().st_mode) == 0o700

    # Local branch isolation
    branch = ensure_local_cron_branch(sym_repo, "nightly-job", run_id="abc123")
    assert branch == "cron/nightly-job/abc123"
    cur = subprocess.run(
        ["git", "-C", str(real_repo), "rev-parse", "--abbrev-ref", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert cur == branch

    # Switch back to main before tick
    subprocess.run(["git", "-C", str(real_repo), "checkout", "main"], check=True, capture_output=True)

    store.save_job(
        {
            "job_id": "bad-push",
            "enabled": True,
            "rrule": "FREQ=DAILY",
            "timezone": "UTC",
            "at": "09:00",
            "steps": 2,
            "command": "env git -C . push origin main",
        }
    )
    store.save_job(
        {
            "job_id": "good-local",
            "enabled": True,
            "rrule": "FREQ=DAILY",
            "timezone": "UTC",
            "at": "09:00",
            "steps": 2,
            "command": "git status",
        }
    )

    seen_jobs: list[dict[str, Any]] = []

    def runner(job_payload: dict[str, Any], _ts: datetime) -> tuple[bool, str]:
        seen_jobs.append(job_payload)
        return True, "local ok"

    rep = run_cron_tick(
        store,
        now_utc=_utc(2026, 12, 14, 9, 0, 10),
        task_runner=runner,
        workspace_dir=sym_repo,
        isolate_branch=True,
    )
    by_id = {occ.job_id: occ for occ in rep.executed}
    assert by_id["bad-push"].status == "refused"
    assert by_id["bad-push"].error == "refused:git_push"
    assert by_id["good-local"].status == "completed"
    assert by_id["good-local"].isolated_branch is not None
    assert by_id["good-local"].isolated_branch.startswith("cron/good-local/")

    # Only good-local invoked task_runner, with pinned realpath + XDG_* env
    assert [j["job_id"] for j in seen_jobs] == ["good-local"]
    assert seen_jobs[0]["workspace_realpath"] == os.path.realpath(str(real_repo))
    assert seen_jobs[0]["pinned_env"]["XDG_STATE_HOME"].startswith(os.path.realpath(str(store.state_dir)))

    # Symlinked XDG dir is rejected
    bad_state = tmp_path / "bad_state"
    bad_state.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (bad_state / "xdg").symlink_to(outside)
    with pytest.raises(CronSymlinkError):
        build_pinned_cron_env(real_repo, bad_state)
