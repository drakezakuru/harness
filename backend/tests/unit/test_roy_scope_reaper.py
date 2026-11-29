"""Реапер осиротевших scope (L8-REAPER): снятие cgroup завершённых задач и журнал.

systemctl подменяется фейком: настоящие unit не трогаются. Проверяется главное:
задача помечена done, scope ещё активен — реапер снимает и пишет запись в журнал;
живые задачи и чужие scope не трогаются ни при каких данных мастера.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from swarmdeck.services import roy_worker
from swarmdeck.services.roy_scope_reaper import (
    FINISH_MARKER,
    JOURNAL_NAME,
    MANIFEST_NAME,
    ScopeController,
    ScopeJournal,
    read_manifest,
    reap_orphan_scopes,
    scope_unit,
)
from swarmdeck.services.roy_worker import ActiveJob, Worker, WorkerConfig


def config(tmp_path, **kw):
    base = dict(
        api_base="http://127.0.0.1:8000",
        node_name="chi1",
        node_id=None,
        token_file=None,
        zones=("swarmdeck",),
        work_root=str(tmp_path),
        base_dir=str(tmp_path / "roy-base"),
        dirprefix=str(tmp_path / "roy-"),
        roy_bin=str(tmp_path / "roy"),
        use_cgroups=False,
    )
    base.update(kw)
    return WorkerConfig(**base)


class FakeScopes:
    """Подмена ScopeController: список активных unit и остановка без systemctl."""

    def __init__(self, active=(), outcome="stopped"):
        self.active = set(active)
        self.outcome = outcome
        self.stopped: list[str] = []
        self.list_calls = 0

    def active_scopes(self):
        self.list_calls += 1
        return frozenset(self.active)

    def stop(self, unit):
        self.stopped.append(unit)
        if self.outcome in ("stopped", "already_gone"):
            self.active.discard(unit)
        return self.outcome


class FakeApi:
    def __init__(self, leases=None):
        self.calls = []
        self.leases = leases

    async def claim(self, payload):
        self.calls.append(("claim", payload))
        return None

    async def heartbeat(self, job_id, *, lease_epoch, progress=None):
        self.calls.append(("heartbeat", job_id, lease_epoch))

    async def complete(self, job_id, *, lease_epoch, result):
        self.calls.append(("complete", job_id, result))

    async def fail(self, job_id, *, lease_epoch, reason, result=None):
        self.calls.append(("fail", job_id, reason))

    async def save_report(self, job_id, *, lease_epoch, content):
        self.calls.append(("save_report", job_id))
        return f"artifact-{job_id}"

    async def node_jobs(self):
        if self.leases is None:
            raise roy_worker.RoyApiError(503, "down")
        return list(self.leases)

    async def close(self):
        pass


def make_agent_dir(
    tmp_path: Path,
    job_id: str = "aaaa1111",
    *,
    cgroup: bool = True,
    finished: bool = False,
    agent_name: str | None = None,
) -> Path:
    name = agent_name or f"job-{job_id}"
    directory = tmp_path / f"roy-{name}"
    directory.mkdir(parents=True, exist_ok=True)
    job = ActiveJob(
        job_id=job_id,
        title="t",
        zone="swarmdeck",
        model=None,
        role="",
        original_prompt="p",
        agent_name=name,
        agent_dir=directory,
        prompt_file=directory / "p.prompt",
        log_file=directory / "agent.log",
        report_file=directory / "REPORT.md",
        pid_file=directory / "roy.pid",
        pid=os.getpid(),
        cgroup=cgroup,
    )
    roy_worker.write_job_manifest(job)
    if finished:
        roy_worker.mark_finished(directory)
    return directory


def journal_lines(tmp_path: Path) -> list[dict]:
    path = tmp_path / roy_worker.JOB_DIR / JOURNAL_NAME
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def reap(tmp_path, scopes, *, active=(), master_active=None, journal=None):
    return reap_orphan_scopes(
        work_root=str(tmp_path),
        dirprefix=str(tmp_path / "roy-"),
        base_dir=str(tmp_path / "roy-base"),
        active_job_ids=active,
        controller=scopes,
        journal=journal or ScopeJournal(tmp_path / roy_worker.JOB_DIR / JOURNAL_NAME),
        master_active=master_active,
        now=1_800_000_000.0,
    )


# ---- имя unit и контракт манифеста ----------------------------------------------------------


def test_scope_unit_matches_launch_argv_including_truncation(tmp_path):
    cfg = config(tmp_path, use_cgroups=True)
    for name in ("job-aaaa1111", "x" * 200, "Job_AB-12"):
        argv = roy_worker.build_launch_argv(cfg, name, Path("/p"))
        stem = next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--unit="))
        assert scope_unit(name) == stem + ".scope"
        assert "--no-block" not in argv
    assert scope_unit("x" * 200) == ("roy-" + "x" * 200)[:120] + ".scope"


def test_reaper_constants_match_worker_contract(tmp_path):
    assert MANIFEST_NAME == roy_worker.JOB_MANIFEST
    assert FINISH_MARKER == roy_worker.FINISH_MARKER
    directory = make_agent_dir(tmp_path)
    assert read_manifest(directory) == roy_worker.read_job_manifest(directory)
    assert read_manifest(tmp_path / "roy-base") is None


# ---- ScopeController: systemctl без shell, подтверждение наблюдением -------------------------


def completed(argv, rc=0, stdout=""):
    return subprocess.CompletedProcess(argv, rc, stdout, "")


def test_active_scopes_parses_and_filters_only_roy_scopes():
    seen = []

    def run(argv, **kw):
        seen.append(argv)
        return completed(
            argv,
            stdout=(
                "roy-job-aaaa1111.scope loaded active running bash roy\n"
                "session-1.scope loaded active running Session 1\n"
                "harness-agent-x.scope loaded active running opencode\n"
                "roy-job-bbbb2222.service loaded active running not a scope\n"
                "мусор без полей\n"
            ),
        )

    scopes = ScopeController(run=run).active_scopes()
    assert scopes == frozenset({"roy-job-aaaa1111.scope"})
    assert seen[0][0] == "systemctl" and "--user" not in seen[0]
    assert "--type=scope" in seen[0] and "--full" in seen[0]
    states = next(arg.split("=", 1)[1] for arg in seen[0] if arg.startswith("--state="))
    assert {"active", "activating", "deactivating", "failed"} <= set(states.split(","))


def test_active_scopes_user_flag_and_unavailable():
    seen = []

    def run(argv, **kw):
        seen.append(argv)
        return completed(argv, rc=1)

    assert ScopeController(user=True, run=run).active_scopes() is None
    assert seen[0][:2] == ["systemctl", "--user"]

    def boom(argv, **kw):
        raise FileNotFoundError("systemctl")

    assert ScopeController(run=boom).active_scopes() is None


def test_stop_confirms_by_observation_not_by_exit_code():
    def run(argv, **kw):
        if "stop" in argv:
            return completed(argv, rc=0)
        return completed(argv, rc=3, stdout="inactive\n")

    assert ScopeController(run=run).stop("roy-job-aaaa1111.scope") == "stopped"


def test_stop_not_loaded_unit_is_already_gone():
    def run(argv, **kw):
        if "stop" in argv:
            return completed(argv, rc=5)
        return completed(argv, rc=4, stdout="inactive\n")

    assert ScopeController(run=run).stop("roy-job-aaaa1111.scope") == "already_gone"


def test_stop_still_active_is_not_claimed_as_stopped():
    def run(argv, **kw):
        if "stop" in argv:
            return completed(argv, rc=0)
        return completed(argv, rc=0, stdout="active\n")

    assert ScopeController(run=run).stop("roy-job-aaaa1111.scope") == "still_active"


def test_stop_unavailable_and_unconfirmed_are_honest():
    def boom(argv, **kw):
        raise OSError("no systemctl")

    assert ScopeController(run=boom).stop("roy-job-aaaa1111.scope") == "unavailable"

    def half(argv, **kw):
        if "stop" in argv:
            return completed(argv, rc=0)
        raise subprocess.TimeoutExpired(argv, 1)

    assert ScopeController(run=half).stop("roy-job-aaaa1111.scope") == "unconfirmed"


def test_stop_refuses_foreign_units():
    for unit in ("session-1.scope", "harness-agent-x.scope", "roy-../etc.scope", "roy-x.service"):
        with pytest.raises(ValueError):
            ScopeController(run=lambda *a, **k: completed(a[0])).stop(unit)


@pytest.mark.parametrize("state", ["failed", "maintenance", "refreshing", "unknown-future-state"])
def test_stop_does_not_certify_unexpected_state_as_gone(state):
    def run(argv, **kw):
        return completed(argv) if "stop" in argv else completed(argv, rc=3, stdout=state)

    assert ScopeController(run=run).stop("roy-job-aaaa1111.scope") == "unconfirmed"


# ---- журнал ----------------------------------------------------------------------------------


def test_journal_is_append_only_jsonl_with_600(tmp_path):
    journal = ScopeJournal(tmp_path / "nested" / JOURNAL_NAME)
    journal.write({"kind": "scope_reaped", "unit": "roy-a.scope", "outcome": "stopped"})
    journal.write({"kind": "scope_reaped", "unit": "roy-b.scope", "outcome": "already_gone"})
    lines = [json.loads(x) for x in journal.path.read_text(encoding="utf-8").splitlines()]
    assert [line["unit"] for line in lines] == ["roy-a.scope", "roy-b.scope"]
    assert oct(journal.path.stat().st_mode & 0o777) == "0o600"


# ---- реапер: приёмка -------------------------------------------------------------------------


def test_done_task_with_active_scope_is_reaped_and_journaled(tmp_path):
    directory = make_agent_dir(tmp_path, finished=True)
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope"})
    report = reap(tmp_path, scopes, master_active=set())
    assert report["reaped"] == [directory.name]
    assert scopes.stopped == ["roy-job-aaaa1111.scope"]
    entries = journal_lines(tmp_path)
    assert len(entries) == 1
    assert entries[0]["kind"] == "scope_reaped"
    assert entries[0]["job_id"] == "aaaa1111"
    assert entries[0]["unit"] == "roy-job-aaaa1111.scope"
    assert entries[0]["reason"] == "finish_marker"
    assert entries[0]["outcome"] == "stopped"
    assert entries[0]["at"]


def test_reaper_never_touches_live_tasks(tmp_path):
    make_agent_dir(tmp_path, finished=True)
    make_agent_dir(tmp_path, "bbbb2222", finished=False)
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope", "roy-job-bbbb2222.scope"})
    report = reap(tmp_path, scopes, active={"aaaa1111"}, master_active={"bbbb2222"})
    assert report["reaped"] == [] and scopes.stopped == []
    assert journal_lines(tmp_path) == []


def test_live_master_lease_takes_precedence_over_stale_finish_marker(tmp_path):
    make_agent_dir(tmp_path, finished=True)
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope"})
    report = reap(tmp_path, scopes, master_active={"aaaa1111"})
    assert report["reaped"] == [] and scopes.stopped == []
    assert journal_lines(tmp_path) == []


def test_reaper_never_touches_foreign_scopes(tmp_path):
    make_agent_dir(tmp_path, finished=True)
    foreign = FakeScopes(
        active={
            "roy-job-aaaa1111.scope",
            "roy-someone-else-99999999.scope",
            "harness-agent-l8.scope",
            "session-1.scope",
        }
    )
    report = reap(tmp_path, foreign, master_active=set())
    assert report["reaped"] == ["roy-job-aaaa1111"]
    assert foreign.stopped == ["roy-job-aaaa1111.scope"]


def test_reaper_skips_foreign_dirs_base_and_symlinks(tmp_path):
    base = tmp_path / "roy-base"
    base.mkdir()
    (base / MANIFEST_NAME).write_text(
        json.dumps({"job_id": "base0000", "agent_name": "base", "cgroup": True}), encoding="utf-8"
    )
    (base / FINISH_MARKER).write_text("stamp", encoding="utf-8")
    other = tmp_path / "not-roy-dir"
    other.mkdir()
    (other / MANIFEST_NAME).write_text(
        json.dumps({"job_id": "other000", "agent_name": "dir", "cgroup": True}), encoding="utf-8"
    )
    link = tmp_path / "roy-link"
    link.symlink_to(base, target_is_directory=True)
    scopes = FakeScopes(active={"roy-base.scope", "roy-dir.scope"})
    report = reap(tmp_path, scopes, master_active=set())
    assert report["reaped"] == [] and scopes.stopped == []


def test_reaper_requires_manifest_tied_to_directory(tmp_path):
    mismatch = make_agent_dir(tmp_path, finished=True, agent_name="job-aaaa1111")
    (mismatch / MANIFEST_NAME).write_text(
        json.dumps({"job_id": "aaaa1111", "agent_name": "job-zzzz9999", "cgroup": True}),
        encoding="utf-8",
    )
    make_agent_dir(tmp_path, "bbbb2222", cgroup=False, finished=True)
    scopes = FakeScopes(active={"roy-job-zzzz9999.scope", "roy-job-bbbb2222.scope"})
    report = reap(tmp_path, scopes, master_active=set())
    assert report["reaped"] == [] and scopes.stopped == []
    assert "roy-job-aaaa1111" in report["skipped"]


def test_master_unreachable_without_marker_is_left_alone(tmp_path):
    make_agent_dir(tmp_path, finished=False)
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope"})
    report = reap(tmp_path, scopes, master_active=None)
    assert report["reaped"] == [] and scopes.stopped == []


def test_master_confirms_terminal_when_job_not_in_node_leases(tmp_path):
    make_agent_dir(tmp_path, finished=False)
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope"})
    report = reap(tmp_path, scopes, master_active={"cccc3333"})
    assert report["reaped"] == ["roy-job-aaaa1111"]
    assert journal_lines(tmp_path)[0]["reason"] == "master_confirmed"


def test_inactive_scope_needs_no_stop(tmp_path):
    make_agent_dir(tmp_path, finished=True)
    scopes = FakeScopes(active=set())
    report = reap(tmp_path, scopes, master_active=set())
    assert report["reaped"] == [] and scopes.stopped == []
    assert journal_lines(tmp_path) == []


def test_failed_stop_is_journaled_and_reported_not_silent(tmp_path):
    make_agent_dir(tmp_path, finished=True)
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope"}, outcome="still_active")
    report = reap(tmp_path, scopes, master_active=set())
    assert report["reaped"] == [] and report["failed"] == ["roy-job-aaaa1111"]
    assert journal_lines(tmp_path)[0]["outcome"] == "still_active"


def test_systemctl_unavailable_is_not_empty_list(tmp_path):
    make_agent_dir(tmp_path, finished=True)

    class Unavailable(FakeScopes):
        def active_scopes(self):
            return None

    scopes = Unavailable()
    report = reap(tmp_path, scopes, master_active=set())
    assert report == {"reaped": [], "failed": [], "skipped": []}
    assert scopes.stopped == []


# ---- lifecycle воркера: done/failed/cancelled сами снимают cgroup ----------------------------


REPORT_VALID = """# REPORT — test

## Что сделано
- сделан пункт задания

## Файлы
- backend/foo.py — создан

## Точки подключения
- backend/foo.py:1 — ничего вставлять не нужно

## Миграции
Не требуются.

## Команды проверки и их итог
- pytest -q — 1 passed

## Что не вышло
- ничего
"""


def active_job(tmp_path: Path, job_id: str = "aaaa1111", **kw) -> ActiveJob:
    directory = tmp_path / f"roy-job-{job_id}"
    directory.mkdir(parents=True, exist_ok=True)
    base = dict(
        job_id=job_id,
        title="t",
        zone="swarmdeck",
        model=None,
        role="",
        original_prompt="p",
        agent_name=f"job-{job_id}",
        agent_dir=directory,
        prompt_file=directory / "p.prompt",
        log_file=directory / "agent.log",
        report_file=directory / "REPORT.md",
        pid_file=directory / "roy.pid",
        pid=None,
        started_at=time.time(),
        last_progress_at=time.time(),
        cgroup=True,
    )
    base.update(kw)
    return ActiveJob(**base)


def worker_with_scopes(tmp_path, scopes, **kw):
    return Worker(
        config(tmp_path, **kw),
        api=FakeApi(),
        scope_controller=scopes,
        scope_journal=ScopeJournal(tmp_path / roy_worker.JOB_DIR / JOURNAL_NAME),
        stopper=lambda pid: "terminated",
    )


def test_complete_stops_scope_and_journals_done(tmp_path):
    job = active_job(tmp_path)
    job.report_file.write_text(REPORT_VALID, encoding="utf-8")
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope"})
    worker = worker_with_scopes(tmp_path, scopes)
    worker.active[job.job_id] = job
    api = FakeApi()
    asyncio.run(worker._complete(api, job))
    assert scopes.stopped == ["roy-job-aaaa1111.scope"]
    assert job.job_id not in worker.active
    entries = journal_lines(tmp_path)
    assert entries[0]["kind"] == "scope_stop"
    assert entries[0]["reason"] == "done"
    assert entries[0]["outcome"] == "stopped"


def test_fail_stops_scope_and_journals_failed(tmp_path, monkeypatch):
    job = active_job(tmp_path, pid=os.getpid())
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope"})
    stopped = []
    worker = Worker(
        config(tmp_path),
        api=FakeApi(),
        scope_controller=scopes,
        stopper=lambda pid: stopped.append(pid) or "terminated",
    )
    monkeypatch.setattr(roy_worker, "pid_matches", lambda pid, directory: True)
    asyncio.run(worker._fail(FakeApi(), job, "no_progress"))
    assert stopped == [os.getpid()]
    assert scopes.stopped == ["roy-job-aaaa1111.scope"]
    assert journal_lines(tmp_path)[0]["reason"] == "failed"


def test_cancel_stops_scope_and_journals_cancelled(tmp_path, monkeypatch):
    job = active_job(tmp_path, pid=os.getpid(), stop_epoch=1)
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope"})
    worker = worker_with_scopes(tmp_path, scopes)
    worker.active[job.job_id] = job
    monkeypatch.setattr(roy_worker, "pid_matches", lambda pid, directory: True)

    async def heartbeat(job_id, *, lease_epoch, progress=None):
        return {"job": {"job_id": job_id, "state": "cancelled", "stop_epoch": 2}}

    api = FakeApi()
    api.heartbeat = heartbeat
    asyncio.run(worker._heartbeat(api, job))
    assert scopes.stopped == ["roy-job-aaaa1111.scope"]
    assert job.job_id not in worker.active
    assert journal_lines(tmp_path)[0]["reason"] == "cancelled"


def test_abandon_stops_scope_on_lost_lease(tmp_path, monkeypatch):
    job = active_job(tmp_path, pid=os.getpid())
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope"})
    worker = worker_with_scopes(tmp_path, scopes)
    worker.active[job.job_id] = job
    monkeypatch.setattr(roy_worker, "pid_matches", lambda pid, directory: True)
    asyncio.run(worker._abandon(job, "lease_lost"))
    assert scopes.stopped == ["roy-job-aaaa1111.scope"]
    assert journal_lines(tmp_path)[0]["reason"] == "lease_lost"


def test_shutdown_stops_scopes_of_active_jobs(tmp_path, monkeypatch):
    job = active_job(tmp_path, pid=os.getpid())
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope"})
    worker = worker_with_scopes(tmp_path, scopes)
    worker.active[job.job_id] = job
    monkeypatch.setattr(roy_worker, "pid_matches", lambda pid, directory: True)
    asyncio.run(worker.shutdown())
    assert scopes.stopped == ["roy-job-aaaa1111.scope"]
    assert journal_lines(tmp_path)[0]["reason"] == "worker_shutdown"


def test_restart_stops_old_scope_before_relaunch(tmp_path, monkeypatch):
    job = active_job(tmp_path, pid=os.getpid())
    job.prompt_file.write_text("p", encoding="utf-8")
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope"})
    launched = []

    def launcher(active):
        launched.append(active.job_id)
        return os.getpid(), True

    worker = Worker(
        config(tmp_path),
        api=FakeApi(),
        scope_controller=scopes,
        launcher=launcher,
        stopper=lambda pid: "terminated",
    )
    monkeypatch.setattr(roy_worker, "pid_matches", lambda pid, directory: True)
    asyncio.run(worker._restart(FakeApi(), job))
    assert launched == [job.job_id]
    assert scopes.stopped == ["roy-job-aaaa1111.scope"]
    assert journal_lines(tmp_path)[0]["reason"] == "restart"


def test_terminal_exit_stops_new_scope_after_restart(tmp_path, monkeypatch):
    job = active_job(tmp_path, pid=os.getpid())
    unit = scope_unit(job.agent_name)
    scopes = FakeScopes(active={unit})
    worker = worker_with_scopes(tmp_path, scopes)
    worker.active[job.job_id] = job

    def launcher(active):
        assert unit not in scopes.active
        scopes.active.add(unit)
        return os.getpid(), True

    worker.launcher = launcher
    monkeypatch.setattr(roy_worker, "pid_matches", lambda pid, directory: True)
    api = FakeApi()

    async def restart_then_cancel():
        await worker._restart(api, job)
        await worker._stop_cancelled(job, "test")

    asyncio.run(restart_then_cancel())
    assert scopes.stopped == [unit, unit]
    assert unit not in scopes.active
    assert [entry["reason"] for entry in journal_lines(tmp_path)] == ["restart", "cancelled"]


def test_no_cgroup_job_does_not_call_systemctl(tmp_path):
    job = active_job(tmp_path, cgroup=False)
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope"})
    worker = worker_with_scopes(tmp_path, scopes)
    asyncio.run(worker._stop_scope(job, "done"))
    assert scopes.stopped == []
    assert journal_lines(tmp_path) == []


def test_worker_without_cgroups_has_no_controller(tmp_path):
    worker = Worker(config(tmp_path), api=FakeApi())
    assert worker.scope_controller is None
    job = active_job(tmp_path)
    asyncio.run(worker._stop_scope(job, "done"))
    asyncio.run(worker._reap_scopes(FakeApi(), now=1000.0))
    assert journal_lines(tmp_path) == []


def test_scope_stop_failure_does_not_break_worker(tmp_path):
    job = active_job(tmp_path)
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope"}, outcome="unavailable")
    worker = worker_with_scopes(tmp_path, scopes)
    outcome = asyncio.run(worker._stop_scope(job, "done"))
    assert outcome == "unavailable"
    assert journal_lines(tmp_path)[0]["outcome"] == "unavailable"


# ---- периодический проход в tick -------------------------------------------------------------


def test_tick_reaps_orphan_scope_of_done_task(tmp_path):
    directory = make_agent_dir(tmp_path, finished=True)
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope"})
    worker = worker_with_scopes(tmp_path, scopes)
    worker.api = FakeApi(leases=[])
    asyncio.run(worker.tick())
    assert scopes.stopped == ["roy-job-aaaa1111.scope"]
    entries = journal_lines(tmp_path)
    assert entries[0]["kind"] == "scope_reaped"
    assert entries[0]["reason"] == "finish_marker"
    assert directory.exists()


def test_reap_pass_is_throttled_and_repeatable(tmp_path):
    make_agent_dir(tmp_path, finished=True)
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope"})
    worker = worker_with_scopes(tmp_path, scopes)
    api = FakeApi(leases=[])
    asyncio.run(worker._reap_scopes(api, now=1000.0))
    asyncio.run(worker._reap_scopes(api, now=1030.0))
    assert scopes.list_calls == 1
    asyncio.run(worker._reap_scopes(api, now=1000.0 + roy_worker.SCOPE_REAP_SEC))
    assert scopes.list_calls == 2
    assert scopes.stopped == ["roy-job-aaaa1111.scope"]


def test_reap_pass_skips_live_task_listed_by_master(tmp_path):
    make_agent_dir(tmp_path, finished=False)
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope"})
    worker = worker_with_scopes(tmp_path, scopes)
    api = FakeApi(leases=[{"job_id": "aaaa1111", "state": "running"}])
    asyncio.run(worker._reap_scopes(api, now=1000.0))
    assert scopes.stopped == []
    assert journal_lines(tmp_path) == []


def test_reap_pass_with_unreachable_master_keeps_unmarked_task(tmp_path):
    make_agent_dir(tmp_path, finished=False)
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope"})
    worker = worker_with_scopes(tmp_path, scopes)
    asyncio.run(worker._reap_scopes(FakeApi(leases=None), now=1000.0))
    assert scopes.stopped == []


# ---- не-complete исход мастера: cgroup снимается даже без подтверждения complete -------------


class FlakyCompleteApi(FakeApi):
    def __init__(self, exc, *, failures=1):
        super().__init__()
        self.exc = exc
        self.failures = failures
        self.complete_calls = 0

    async def complete(self, job_id, *, lease_epoch, result):
        self.complete_calls += 1
        if self.complete_calls <= self.failures:
            raise self.exc
        self.calls.append(("complete", job_id, result))


def test_recovery_retries_report_delivery_without_requeue_or_model_replay(tmp_path, monkeypatch):
    job = active_job(tmp_path, pid=12345)
    job.pid_file.write_text("12345\n", encoding="ascii")
    job.report_file.write_text(REPORT_VALID, encoding="utf-8")
    roy_worker.write_job_manifest(job)
    monkeypatch.setattr(roy_worker, "pid_alive", lambda pid: False)
    unit = scope_unit(job.agent_name)
    scopes = FakeScopes(active={unit})
    worker = worker_with_scopes(tmp_path, scopes)
    api = FlakyCompleteApi(roy_worker.RoyApiError(503, "master down"))
    worker.api = api
    launches = []
    worker.launcher = lambda active: (launches.append(active.job_id) or (None, False))

    async def recover_then_tick():
        result = await worker.recover(api)
        assert result["requeued"] == result["completed"] == []
        assert job.job_id in worker.active
        assert not (job.agent_dir / FINISH_MARKER).exists()
        assert scopes.stopped == [unit] and unit not in scopes.active
        assert api.complete_calls == 1
        for _ in range(worker.heartbeat_failure_limit):
            await worker._heartbeat_failed(api, worker.active[job.job_id], OSError("offline"))
        await worker.tick()

    asyncio.run(recover_then_tick())
    assert not launches
    assert not any(call[0] == "fail" for call in api.calls)
    assert api.complete_calls == 2
    assert job.job_id not in worker.active
    assert (job.agent_dir / FINISH_MARKER).exists()
    assert [entry["reason"] for entry in journal_lines(tmp_path)] == ["done_unconfirmed"]


def test_api_error_after_model_done_still_reaps_scope_and_retries_completion(tmp_path):
    job = active_job(tmp_path)
    job.report_file.write_text(REPORT_VALID, encoding="utf-8")
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope"})
    worker = worker_with_scopes(tmp_path, scopes)
    worker.active[job.job_id] = job
    api = FlakyCompleteApi(roy_worker.RoyApiError(503, "master down"))

    asyncio.run(worker._complete(api, job))
    assert scopes.stopped == ["roy-job-aaaa1111.scope"]
    assert job.job_id in worker.active
    assert not (job.agent_dir / roy_worker.FINISH_MARKER).exists()
    first = journal_lines(tmp_path)
    assert len(first) == 1
    assert first[0]["kind"] == "scope_stop"
    assert first[0]["reason"] == "done_unconfirmed"
    assert first[0]["outcome"] == "stopped"

    asyncio.run(worker._complete(api, job))
    assert api.complete_calls == 2
    assert scopes.stopped == ["roy-job-aaaa1111.scope"]
    assert job.job_id not in worker.active
    assert (job.agent_dir / roy_worker.FINISH_MARKER).exists()
    assert len(journal_lines(tmp_path)) == 1


def test_http_error_after_model_done_still_reaps_scope(tmp_path):
    job = active_job(tmp_path)
    job.report_file.write_text(REPORT_VALID, encoding="utf-8")
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope"})
    worker = worker_with_scopes(tmp_path, scopes)
    worker.active[job.job_id] = job
    api = FlakyCompleteApi(httpx.ConnectError("network down"))

    asyncio.run(worker._complete(api, job))
    assert scopes.stopped == ["roy-job-aaaa1111.scope"]
    assert journal_lines(tmp_path)[0]["reason"] == "done_unconfirmed"
    assert job.job_id in worker.active


def test_unexpected_complete_error_still_reaps_scope_and_allows_retry(tmp_path):
    job = active_job(tmp_path)
    job.report_file.write_text(REPORT_VALID, encoding="utf-8")
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope"})
    worker = worker_with_scopes(tmp_path, scopes)
    worker.active[job.job_id] = job
    api = FlakyCompleteApi(OSError("driver broke"))

    asyncio.run(worker._complete(api, job))
    assert scopes.stopped == ["roy-job-aaaa1111.scope"]
    assert journal_lines(tmp_path)[0]["reason"] == "done_unconfirmed"
    assert job.job_id in worker.active
    assert not (job.agent_dir / roy_worker.FINISH_MARKER).exists()

    asyncio.run(worker._complete(api, job))
    assert api.complete_calls == 2
    assert scopes.stopped == ["roy-job-aaaa1111.scope"]
    assert job.job_id not in worker.active
    assert (job.agent_dir / roy_worker.FINISH_MARKER).exists()


def test_usage_settlement_failure_does_not_block_scope_cleanup(tmp_path, monkeypatch):
    job = active_job(tmp_path)
    job.report_file.write_text(REPORT_VALID, encoding="utf-8")
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope"})
    worker = worker_with_scopes(tmp_path, scopes)
    worker.active[job.job_id] = job

    async def broken_settlement(api, active):
        raise RuntimeError("price table broken")

    monkeypatch.setattr(roy_worker.roy_budget_client, "settle_usage", broken_settlement)
    asyncio.run(worker._complete(FakeApi(), job))
    assert scopes.stopped == ["roy-job-aaaa1111.scope"]
    assert journal_lines(tmp_path)[0]["reason"] == "done"
    assert (job.agent_dir / roy_worker.FINISH_MARKER).exists()
    assert job.job_id not in worker.active


def test_failed_scope_stop_is_retried_and_success_is_idempotent(tmp_path):
    job = active_job(tmp_path)
    scopes = FakeScopes(active={"roy-job-aaaa1111.scope"}, outcome="still_active")
    worker = worker_with_scopes(tmp_path, scopes)

    assert asyncio.run(worker._stop_scope(job, "done")) == "still_active"
    assert job.scope_stopped is False
    scopes.outcome = "stopped"
    assert asyncio.run(worker._stop_scope(job, "done")) == "stopped"
    assert job.scope_stopped is True
    assert asyncio.run(worker._stop_scope(job, "done")) is None
    assert scopes.stopped == ["roy-job-aaaa1111.scope", "roy-job-aaaa1111.scope"]
    assert [entry["outcome"] for entry in journal_lines(tmp_path)] == ["still_active", "stopped"]


@pytest.mark.parametrize("terminal", ["_stop_cancelled", "_abandon"])
@pytest.mark.parametrize("outcome", ["stopped", "unavailable"])
def test_overlay_discard_requires_confirmed_scope_stop(tmp_path, monkeypatch, terminal, outcome):
    job = active_job(tmp_path, workspace="overlay")
    roy_worker.write_job_manifest(job)
    unit = scope_unit(job.agent_name)
    scopes = FakeScopes(active={unit}, outcome=outcome)
    worker = worker_with_scopes(tmp_path, scopes)
    worker.active[job.job_id] = job
    discarded = []

    def discard(directory, **kw):
        assert unit not in scopes.active
        discarded.append(directory)

    monkeypatch.setattr(roy_worker.roy_overlay, "discard_if_overlay", discard)
    asyncio.run(getattr(worker, terminal)(job, "test"))
    assert job.job_id not in worker.active
    assert scopes.stopped == [unit]
    if outcome == "stopped":
        assert discarded == [job.agent_dir]
    else:
        assert discarded == []
        assert (job.agent_dir / MANIFEST_NAME).is_file()
        scopes.outcome = "stopped"
        asyncio.run(worker._reap_scopes(FakeApi(), now=1000))
        assert unit not in scopes.active
        assert journal_lines(tmp_path)[-1]["kind"] == "scope_reaped"


@pytest.mark.parametrize("manager_available", [True, False])
def test_retention_preserves_manifest_until_scope_is_gone(tmp_path, monkeypatch, manager_available):
    job = active_job(tmp_path)
    roy_worker.write_job_manifest(job)
    roy_worker.mark_finished(job.agent_dir, at=1000)
    unit = scope_unit(job.agent_name)
    scopes = FakeScopes(active={unit})
    worker = worker_with_scopes(tmp_path, scopes, retention_days=1)
    now = 200_000
    if not manager_available:
        with monkeypatch.context() as patch:
            patch.setattr(scopes, "active_scopes", lambda: None)
            asyncio.run(worker._cleanup(now))
    else:
        asyncio.run(worker._cleanup(now))
    assert (job.agent_dir / MANIFEST_NAME).is_file()
    asyncio.run(worker._reap_scopes(FakeApi(), now=now))
    assert unit not in scopes.active
    asyncio.run(worker._cleanup(now + 3600))
    assert not job.agent_dir.exists()
    assert [entry["outcome"] for entry in journal_lines(tmp_path)] == ["stopped"]
