"""Воркер мастера-роя: гейт ресурсов, авто max_agents, запуск через roy, watchdog, API.

Сеть и процессы не поднимаются: HTTP — через httpx.MockTransport, launcher/stopper — подменённые
функции. PG не нужен.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import httpx
import pytest

from swarmdeck.services import roy_worker
from swarmdeck.services.roy_worker import (
    ActiveJob,
    ResourceSnapshot,
    RoyApi,
    RoyApiError,
    Worker,
    WorkerConfig,
    WorkerError,
    WorkerLimits,
)


def snapshot(**kw):
    base = dict(ram_total_mb=8192, ram_free_mb=7000, load1=0.2, cpu_count=4, disk_free_gb=300.0)
    base.update(kw)
    return ResourceSnapshot(**base)


def config(tmp_path, **kw):
    base = dict(
        api_base="http://127.0.0.1:8000",
        node_name="chi1",
        node_id="11111111-1111-1111-1111-111111111111",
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


def test_parse_meminfo_and_measure(tmp_path):
    assert roy_worker.parse_meminfo("MemTotal: 8192000 kB\nMemAvailable: 4096000 kB\n") == (8000, 4000)
    assert roy_worker.parse_meminfo("MemTotal: 3000 kB\nMemFree: 2000 kB\n") == (2, 1)
    with pytest.raises(WorkerError):
        roy_worker.parse_meminfo("MemFree: 1 kB")


def test_auto_max_agents_respects_ram_cpu_and_hard_cap():
    limits = WorkerLimits()
    assert roy_worker.auto_max_agents(snapshot(ram_total_mb=8192), limits) == 2
    assert roy_worker.auto_max_agents(snapshot(ram_total_mb=4096, cpu_count=2), limits) == 1
    assert roy_worker.auto_max_agents(snapshot(ram_total_mb=65536, cpu_count=32), limits) == limits.hard_cap
    small = WorkerLimits(ram_per_agent_mb=512, ram_reserve_mb=256, cpu_per_agent=0.5, cpu_reserve=0, hard_cap=8)
    assert roy_worker.auto_max_agents(snapshot(ram_total_mb=8192, cpu_count=4), small) == 8


def test_gate_reasons_are_explicit():
    limits = WorkerLimits()
    assert roy_worker.resource_gate(snapshot(), 0, limits).reason == "ok"
    assert roy_worker.resource_gate(snapshot(), 2, limits).reason == "slots_full"
    assert roy_worker.resource_gate(snapshot(ram_free_mb=2000), 0, limits).reason == "low_ram"
    assert roy_worker.resource_gate(snapshot(disk_free_gb=10), 0, limits).reason == "low_disk"
    assert roy_worker.resource_gate(snapshot(load1=9), 0, limits).reason == "high_load"
    configured = roy_worker.resource_gate(snapshot(), 0, limits, configured_max=1)
    assert configured.max_agents == 1 and configured.free_slots == 1


def test_job_requirements_are_checked_before_claim():
    limits = WorkerLimits()
    assert roy_worker.job_requirements({"requires": {"ram_mb": 1024, "cpu": 500, "disk_gb": 2}}) == {
        "ram_mb": 1024,
        "cpu_millicores": 500,
        "disk_gb": 2,
    }
    assert roy_worker.job_requirements({"requires": '{"ram": 9000}'}) == {"ram_mb": 9000}
    assert roy_worker.requirement_reason(snapshot(), limits, {"requires": {"ram_mb": 9000}}) == "requires_ram"
    assert roy_worker.requirement_reason(snapshot(), limits, {"requires": {"disk_gb": 500}}) == "requires_disk"
    assert roy_worker.requirement_reason(snapshot(), limits, {"requires": {"cpu_millicores": 99999}}) == "requires_cpu"


def test_agent_name_is_path_safe_and_bounded():
    name = roy_worker.agent_name("abcdef12-3456", "Почини ОЧЕНЬ длинное название", "swarmdeck")
    assert name.endswith("-abcdef12") and len(name) <= 63
    assert roy_worker.agent_name("abcdef12", "!!!", "swarmdeck") == "job-abcdef12"
    for bad in ("../x", "a b", "", "a/b"):
        with pytest.raises(WorkerError):
            roy_worker.agent_name(bad, "x")


def test_write_prompt_is_600_and_adds_report_footer(tmp_path):
    path = roy_worker.write_prompt(tmp_path / "p.prompt", "сделай задачу")
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert "REPORT.md" in path.read_text(encoding="utf-8")
    again = roy_worker.write_prompt(path, "уже есть REPORT.md")
    assert again.read_text(encoding="utf-8") == "уже есть REPORT.md"


def test_report_contract_rejects_skeleton_and_accepts_full():
    assert 700 <= len(REPORT_SKELETON.encode("utf-8")) <= 1100
    assert roy_worker.report_contract_gaps(REPORT_SKELETON)
    assert roy_worker.report_contract_gaps(REPORT_VALID) == []
    assert roy_worker.report_contract_gaps("# Отчёт\n\n## Что сделано\n- сделано\n")


def test_report_contract_rejects_placeholder_in_any_section():
    partial = REPORT_VALID.replace("- ничего", "- (заполняется по ходу работы)")
    gaps = roy_worker.report_contract_gaps(partial)
    assert gaps and "Что не вышло" in gaps[0]


def test_report_contract_counts_subheading_body_as_content():
    nested = REPORT_VALID.replace("- ничего", "### Подробности\n- реальный итог")
    assert roy_worker.report_contract_gaps(nested) == []


def test_worker_fails_skeleton_report_with_report_contract(tmp_path, monkeypatch):
    roy = tmp_path / "roy"
    roy.write_text("#!/bin/bash\n")
    cfg = config(tmp_path, roy_bin=str(roy))
    api = FakeApi([{"job_id": "cafebabe", "title": "x", "prompt": "p", "lease_epoch": 1}])

    def launcher(active: ActiveJob):
        active.agent_dir.mkdir(parents=True, exist_ok=True)
        active.log_file.write_text("x", encoding="utf-8")
        active.report_file.write_text(REPORT_SKELETON, encoding="utf-8")
        return os.getpid(), False

    worker = Worker(
        cfg,
        api=api,
        limits=WorkerLimits(ram_per_agent_mb=512, ram_reserve_mb=128),
        snapshotter=lambda: snapshot(),
        launcher=launcher,
    )
    monkeypatch.setattr(roy_worker, "pid_alive", lambda pid: True)
    __import__("asyncio").run(worker.tick())
    monkeypatch.setattr(roy_worker, "pid_alive", lambda pid: False)
    __import__("asyncio").run(worker.tick())
    failed = [call for call in api.calls if call[0] == "fail"]
    assert failed and failed[0][2] == "report_contract"
    assert not [call for call in api.calls if call[0] == "complete"]
    assert not [call for call in api.calls if call[0] == "save_report"]
    assert "cafebabe" not in worker.active


def test_launch_argv_uses_bash_roy_and_optional_cgroups(tmp_path):
    cfg = config(tmp_path, use_cgroups=False)
    assert roy_worker.build_launch_argv(cfg, "roy-a", Path("/p")) == ["/bin/bash", cfg.roy_bin, "launch", "roy-a", "/p"]
    cfg = config(tmp_path, use_cgroups=True)
    argv = roy_worker.build_launch_argv(cfg, "roy-a", Path("/p"), "ds/model")
    assert argv[:2] == ["systemd-run", "--scope"] and "MemoryMax=3072M" in argv
    assert "CPUQuota=100%" in argv and argv[-1] == "ds/model"
    user = roy_worker.build_launch_argv(cfg, "roy-a", Path("/p"), user_scope=True)
    assert user[:2] == ["systemd-run", "--user"]


def test_pid_helpers_use_proc_and_cwd(tmp_path):
    proc = tmp_path / "proc"
    entry = proc / "4242"
    entry.mkdir(parents=True)
    (entry / "stat").write_text("4242 (opencode) S 1 4242 4242 0 0", encoding="ascii")
    (entry / "cwd").symlink_to(tmp_path / "agent")
    assert roy_worker.pid_alive(4242, proc_root=str(proc))
    assert not roy_worker.pid_alive(9999, proc_root=str(proc))
    assert roy_worker.pid_workdir(4242, proc_root=str(proc)) == str(tmp_path / "agent")
    assert roy_worker.pid_matches(4242, tmp_path / "agent", proc_root=str(proc))
    assert not roy_worker.pid_matches(4242, tmp_path / "other", proc_root=str(proc))


def test_wait_for_pid_reads_pid_file(tmp_path):
    pidfile = tmp_path / "roy.pid"
    pidfile.write_text(str(os.getpid()), encoding="ascii")
    assert roy_worker.wait_for_pid(pidfile, timeout_sec=0.2) == os.getpid()
    assert roy_worker.wait_for_pid(tmp_path / "none", timeout_sec=0.1) is None


def test_rotate_log_keeps_three_files(tmp_path):
    path = tmp_path / "agent.log"
    path.write_text("x" * 50, encoding="utf-8")
    assert roy_worker.rotate_log(path, max_bytes=10, backups=3) is True
    assert path.stat().st_size == 0
    assert (tmp_path / "agent.log.1").read_text() == "x" * 50
    (tmp_path / "agent.log.1").write_text("old1")
    (tmp_path / "agent.log.2").write_text("old2")
    path.write_text("y" * 20)
    roy_worker.rotate_log(path, max_bytes=10, backups=3)
    assert (tmp_path / "agent.log.1").read_text() == "y" * 20
    assert (tmp_path / "agent.log.2").read_text() == "old1"


def test_stop_process_group_sends_term_then_kill():
    calls = []
    alive = {"value": True}

    def kill(pgid, sig):
        calls.append((pgid, sig))
        if sig == 15:
            alive["value"] = False

    result = roy_worker.stop_process_group(
        42,
        timeout_sec=0.2,
        kill=kill,
        group_alive=lambda _pgid: alive["value"],
        sleep=lambda _s: None,
        monotonic=lambda: 0.0,
        getpgid=lambda _pid: 42,
    )
    assert result == "terminated" and calls[0] == (42, 15)


def test_stop_process_group_kills_after_grace():
    calls = []

    def kill(pgid, sig):
        calls.append((pgid, sig))

    now = {"value": 0.0}

    def clock():
        now["value"] += 0.05
        return now["value"]

    result = roy_worker.stop_process_group(
        42,
        timeout_sec=0.1,
        kill=kill,
        group_alive=lambda _pgid: True,
        sleep=lambda _s: None,
        monotonic=clock,
        getpgid=lambda _pid: 42,
    )
    assert result == "killed" and calls[-1] == (42, 9)


def test_stop_refuses_pid_one():
    with pytest.raises(WorkerError):
        roy_worker.stop_process_group(1)


def test_watchdog_decision_matrix():
    common = dict(now=1000.0, last_progress_at=0.0, stale_sec=900, restarts=0)
    assert roy_worker.watchdog_action(**common, process_alive=True) == "restart"
    assert roy_worker.watchdog_action(**dict(common, restarts=1), process_alive=True) == "fail"
    assert roy_worker.watchdog_action(**dict(common, last_progress_at=900.0), process_alive=True) == "ok"
    assert roy_worker.watchdog_action(**common, process_alive=False, report_exists=True) == "done"
    assert roy_worker.watchdog_action(**common, process_alive=False) == "finished_without_report"
    assert roy_worker.watchdog_action(**common, process_alive=True, report_exists=True) == "restart"
    assert roy_worker.watchdog_action(**common, process_alive=False, process_ok=False) == "lost"


def test_cleanup_only_removes_finished_and_old(tmp_path):
    old = tmp_path / "roy-old"
    fresh = tmp_path / "roy-fresh"
    base = tmp_path / "roy-base"
    other = tmp_path / "not-roy"
    for path in (old, fresh, base, other):
        path.mkdir()
    roy_worker.mark_finished(old, at=time.time() - 8 * 86400)
    roy_worker.mark_finished(fresh, at=time.time() - 2 * 86400)
    roy_worker.mark_finished(base, at=time.time() - 30 * 86400)
    removed = roy_worker.cleanup_expired(
        work_root=str(tmp_path),
        dirprefix=str(tmp_path / "roy-"),
        base_dir=str(base),
        retention_days=7,
    )
    assert removed == ["roy-old"] and not old.exists()
    assert fresh.exists() and base.exists() and other.exists()


def test_home_quota_and_directory_size(tmp_path):
    home = tmp_path / "roy-a" / ".home"
    home.mkdir(parents=True)
    (home / "f").write_bytes(b"x" * 100)
    assert roy_worker.directory_size(home) == 100
    assert not roy_worker._home_quota_exceeded(tmp_path / "roy-a", 101)
    assert roy_worker._home_quota_exceeded(tmp_path / "roy-a", 100)


def test_token_file_requires_600(tmp_path):
    path = tmp_path / "token"
    path.write_text("secret-token")
    os.chmod(path, 0o644)
    with pytest.raises(WorkerError):
        roy_worker.load_token_file(str(path))
    os.chmod(path, 0o600)
    assert roy_worker.load_token_file(str(path)) == "secret-token"


def test_config_from_env_validates_and_hides_token(tmp_path):
    token = tmp_path / "token"
    token.write_text("TOPSECRET-TOKEN")
    os.chmod(token, 0o600)
    cfg = WorkerConfig.from_env(
        {
            "SWARMDECK_ROY_NODE_TOKEN_FILE": str(token),
            "SWARMDECK_ROY_NODE_NAME": "chi1",
            "SWARMDECK_ROY_ZONES": "swarmdeck,site",
            "SWARMDECK_ROY_WORK_ROOT": str(tmp_path),
            "SWARMDECK_ROY_DIRPREFIX": str(tmp_path / "roy-"),
            "SWARMDECK_ROY_BASE": str(tmp_path / "roy-base"),
            "SWARMDECK_ROY_API_BASE": "http://127.0.0.1:8000",
        }
    )
    assert cfg.zones == ("swarmdeck", "site") and "TOPSECRET" not in repr(cfg)
    with pytest.raises(WorkerError):
        WorkerConfig.from_env({"SWARMDECK_ROY_NODE_TOKEN_FILE": str(token), "SWARMDECK_ROY_ZONES": "Bad Zone"})


def test_api_claim_unwraps_and_authenticates():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"job": {"job_id": "j1", "prompt": "p"}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")
    api = RoyApi("http://test", "tok", node_name="chi1", client=client)
    job = __import__("asyncio").run(api.claim({"node": "chi1"}))
    assert job == {"job_id": "j1", "prompt": "p"}
    assert seen["auth"] == "Bearer tok" and seen["body"] == {"node": "chi1"}


def test_api_no_job_and_error():
    def handler(request):
        return httpx.Response(204) if request.url.path.endswith("/claim") else httpx.Response(
            409, json={"error": {"code": "state_conflict"}}
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")
    api = RoyApi("http://test", "tok", node_name="chi1", client=client)
    assert __import__("asyncio").run(api.claim({})) is None
    with pytest.raises(RoyApiError) as caught:
        __import__("asyncio").run(api.complete("j1", lease_epoch=3, result={}))
    assert caught.value.code == "state_conflict"


REPORT_VALID = """# REPORT — test

agent: test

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

REPORT_SKELETON = """# REPORT — test

agent: test

## Что сделано
- (заполняется по ходу работы)
- ...
- (заполняется по ходу работы)

## Файлы
- (заполняется по ходу работы)
- ...
- (заполняется по ходу работы)

## Точки подключения
- (заполняется по ходу работы)
- ...
- (заполняется по ходу работы)

## Миграции
- (заполняется по ходу работы)
- ...
- (заполняется по ходу работы)

## Команды проверки и их итог
- (заполняется по ходу работы)
- ...
- (заполняется по ходу работы)

## Что не вышло
- (заполняется по ходу работы)
- ...
- (заполняется по ходу работы)
"""


class FakeApi:
    def __init__(self, jobs):
        self.jobs = list(jobs)
        self.calls = []

    async def claim(self, payload):
        self.calls.append(("claim", payload))
        return self.jobs.pop(0) if self.jobs else None

    async def save_report(self, job_id, *, lease_epoch, content):
        self.calls.append(("save_report", job_id, len(content)))
        return f"artifact-{job_id}"

    async def heartbeat(self, job_id, *, lease_epoch, progress=None):
        self.calls.append(("heartbeat", job_id, lease_epoch))

    async def complete(self, job_id, *, lease_epoch, result):
        self.calls.append(("complete", job_id, result))

    async def fail(self, job_id, *, lease_epoch, reason, result=None):
        self.calls.append(("fail", job_id, reason))

    async def close(self):
        pass


@pytest.mark.parametrize("has_pid_file", [True, False])
async def test_recover_retries_report_delivery_without_relaunch(tmp_path, monkeypatch, has_pid_file):
    directory = tmp_path / "roy-finished"
    directory.mkdir()
    if has_pid_file:
        (directory / "roy.pid").write_text("12345", encoding="ascii")
    (directory / "REPORT.md").write_text(REPORT_VALID, encoding="utf-8")
    (directory / roy_worker.JOB_MANIFEST).write_text(
        json.dumps({"job_id": "deadbeef", "lease_epoch": 7, "model": "own/gpt-6.1-sol"}),
        encoding="utf-8",
    )
    marker = directory / roy_worker.FINISH_MARKER
    monkeypatch.setattr(roy_worker, "pid_alive", lambda _: False)

    class Api(FakeApi):
        async def complete(self, job_id, *, lease_epoch, result):
            self.calls.append(("complete", job_id, lease_epoch, result["artifact_id"]))
            if sum(call[0] == "complete" for call in self.calls) <= 2:
                raise httpx.ReadTimeout("no completion acknowledgement")

        async def heartbeat(self, job_id, *, lease_epoch, progress=None):
            raise httpx.ReadTimeout("master unavailable")

    def launcher(_):
        pytest.fail("recovery must not launch a process")

    api = Api([])
    cfg = config(tmp_path, configured_max_agents=1)
    worker = Worker(cfg, api=api, launcher=launcher, snapshotter=snapshot)
    recovered = await worker.recover(api)
    assert not recovered["completed"] and not recovered["requeued"] and not marker.exists()
    for _ in range(worker.heartbeat_failure_limit):
        await worker._heartbeats(api, worker.clock())
    await worker.shutdown()
    assert not marker.exists()

    worker = Worker(cfg, api=api, launcher=launcher, snapshotter=snapshot)
    recovered = await worker.recover(api)
    assert not recovered["completed"] and not recovered["requeued"] and not marker.exists()
    await worker.tick()
    assert marker.exists() and not worker.active
    assert (directory / "REPORT.md").read_text(encoding="utf-8") == REPORT_VALID
    calls = list(api.calls)
    assert [call for call in calls if call[0] == "complete"] == [
        ("complete", "deadbeef", 7, "artifact-deadbeef"),
    ] * 3
    assert not [call for call in calls if call[0] == "fail"]
    await worker.recover(api)
    assert api.calls == calls


def test_worker_claims_launches_and_completes(tmp_path, monkeypatch):
    roy = tmp_path / "roy"
    roy.write_text("#!/bin/bash\n")
    cfg = config(tmp_path, roy_bin=str(roy))
    job = {
        "job_id": "abcdef12",
        "title": "задача",
        "zone": "swarmdeck",
        "prompt": "сделай",
        "lease_epoch": 5,
    }
    api = FakeApi([job])

    def launcher(active: ActiveJob):
        active.agent_dir.mkdir(parents=True, exist_ok=True)
        active.log_file.write_text("шаг 1\n", encoding="utf-8")
        active.report_file.write_text(REPORT_VALID, encoding="utf-8")
        return os.getpid(), False

    worker = Worker(
        cfg,
        api=api,
        limits=WorkerLimits(ram_per_agent_mb=512, ram_reserve_mb=128),
        snapshotter=lambda: snapshot(),
        launcher=launcher,
    )
    monkeypatch.setattr(roy_worker, "pid_alive", lambda pid: True)
    monkeypatch.setattr(roy_worker, "pid_matches", lambda pid, directory: True)
    __import__("asyncio").run(worker.tick())
    assert any(call[0] == "heartbeat" for call in api.calls)
    assert "abcdef12" in worker.active
    monkeypatch.setattr(roy_worker, "pid_alive", lambda pid: False)
    __import__("asyncio").run(worker.tick())
    completed = [call for call in api.calls if call[0] == "complete"]
    assert completed and completed[0][2]["report_path"].endswith("REPORT.md")
    assert completed[0][2]["artifact_id"] == "artifact-abcdef12"
    assert "abcdef12" not in worker.active


def test_worker_stops_process_group_when_cancel_epoch_arrives(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    api = FakeApi([])

    async def heartbeat(job_id, *, lease_epoch, progress=None):
        api.calls.append(("heartbeat", job_id, lease_epoch))
        return {"job": {"job_id": job_id, "state": "cancelled", "stop_epoch": 2}}

    api.heartbeat = heartbeat
    stopped = []
    worker = Worker(
        cfg,
        api=api,
        limits=WorkerLimits(ram_per_agent_mb=512, ram_reserve_mb=128),
        snapshotter=lambda: snapshot(),
        stopper=lambda pid: stopped.append(pid) or "terminated",
    )
    directory = tmp_path / "roy-cancel"
    directory.mkdir()
    job = ActiveJob(
        job_id="c0c0c0c0",
        title="t",
        zone="swarmdeck",
        model=None,
        role="",
        original_prompt="p",
        agent_name="c-c0c0c0c0",
        agent_dir=directory,
        prompt_file=directory / "p.prompt",
        log_file=directory / "agent.log",
        report_file=directory / "REPORT.md",
        pid_file=directory / "roy.pid",
        pid=os.getpid(),
        stop_epoch=1,
        started_at=0.0,
        last_progress_at=0.0,
        last_heartbeat_at=0.0,
    )
    worker.active[job.job_id] = job
    monkeypatch.setattr(roy_worker, "pid_matches", lambda pid, directory: True)

    __import__("asyncio").run(worker._heartbeats(api, now=10_000.0))

    assert stopped == [os.getpid()]
    assert job.job_id not in worker.active
    assert (directory / roy_worker.FINISH_MARKER).exists()


def test_worker_fails_job_without_report(tmp_path, monkeypatch):
    roy = tmp_path / "roy"
    roy.write_text("#!/bin/bash\n")
    cfg = config(tmp_path, roy_bin=str(roy))
    api = FakeApi([{"job_id": "deadbeef", "title": "x", "prompt": "p", "lease_epoch": 1}])

    def launcher(active: ActiveJob):
        active.agent_dir.mkdir(parents=True, exist_ok=True)
        active.log_file.write_text("x", encoding="utf-8")
        return os.getpid(), False

    worker = Worker(
        cfg,
        api=api,
        limits=WorkerLimits(ram_per_agent_mb=512, ram_reserve_mb=128),
        snapshotter=lambda: snapshot(),
        launcher=launcher,
    )
    monkeypatch.setattr(roy_worker, "pid_alive", lambda pid: False)
    __import__("asyncio").run(worker.tick())
    __import__("asyncio").run(worker.tick())
    failed = [call for call in api.calls if call[0] == "fail"]
    assert failed and failed[0][2] == "exit_without_report"


def test_worker_restarts_stalled_job_with_continuation(tmp_path):
    roy = tmp_path / "roy"
    roy.write_text("#!/bin/bash\n")
    cfg = config(tmp_path, roy_bin=str(roy), stale_sec=60)
    api = FakeApi([])
    stopped = []
    launched = []

    def launcher(active: ActiveJob):
        launched.append(active.restarts)
        active.agent_dir.mkdir(parents=True, exist_ok=True)
        active.log_file.write_text("new", encoding="utf-8")
        return os.getpid(), False

    worker = Worker(
        cfg,
        api=api,
        limits=WorkerLimits(ram_per_agent_mb=512, ram_reserve_mb=128),
        snapshotter=lambda: snapshot(),
        launcher=launcher,
        stopper=lambda pid: stopped.append(pid) or "terminated",
    )
    job = ActiveJob(
        job_id="aaaa1111",
        title="t",
        zone="swarmdeck",
        model=None,
        role="",
        original_prompt="исходная задача",
        agent_name="t-aaaa1111",
        agent_dir=tmp_path / "roy-t-aaaa1111",
        prompt_file=tmp_path / "roy-t-aaaa1111" / "p.prompt",
        log_file=tmp_path / "roy-t-aaaa1111" / "agent.log",
        report_file=tmp_path / "roy-t-aaaa1111" / "REPORT.md",
        pid_file=tmp_path / "roy-t-aaaa1111" / "roy.pid",
        pid=os.getpid(),
        started_at=0.0,
        last_progress_at=0.0,
        last_heartbeat_at=0.0,
    )
    job.prompt_file.parent.mkdir(parents=True, exist_ok=True)
    job.prompt_file.write_text("исходная задача")
    job.log_file.write_text("old")
    signature = job.log_file.stat()
    job.last_log_size, job.last_log_mtime = signature.st_size, signature.st_mtime
    worker.active[job.job_id] = job
    import swarmdeck.services.roy_worker as module

    original_alive, original_match = module.pid_alive, module.pid_matches
    module.pid_alive, module.pid_matches = lambda pid: True, lambda pid, directory: True
    try:
        __import__("asyncio").run(worker._reap(api, now=10_000.0))
    finally:
        module.pid_alive, module.pid_matches = original_alive, original_match
    assert stopped and launched == [1]
    assert "ПРОДОЛЖИ С МЕСТА" in job.prompt_file.read_text(encoding="utf-8")
    assert any(call[0] == "heartbeat" for call in api.calls)


def test_dry_run_does_not_need_token(tmp_path):
    result = roy_worker.dry_run(config(tmp_path), WorkerLimits(ram_per_agent_mb=512, ram_reserve_mb=128))
    assert result["node"] == "chi1" and result["gate"]["max_agents"] >= 1
    assert "token" not in json.dumps(result)

def test_worker_rejects_job_of_foreign_zone(tmp_path):
    cfg = config(tmp_path)
    api = FakeApi([])
    worker = Worker(
        cfg,
        api=api,
        limits=WorkerLimits(ram_per_agent_mb=512, ram_reserve_mb=128),
        snapshotter=lambda: snapshot(),
    )
    import asyncio

    asyncio.run(
        worker._start(
            api,
            {"job_id": "aaaabbbb", "zone": "site", "prompt": "x", "lease_epoch": 1},
            snapshot(),
            roy_worker.resource_gate(snapshot(), 0, worker.limits),
        )
    )
    assert any(call[0] == "fail" and call[2] == "zone_not_allowed" for call in api.calls)
    assert worker.active == {}


def test_stop_orphans_touches_only_matching_dirs(tmp_path):
    own = tmp_path / "roy-own"
    foreign_cwd = tmp_path / "roy-foreign"
    base = tmp_path / "roy-base"
    for path in (own, foreign_cwd, base):
        path.mkdir()
    (own / "roy.pid").write_text(str(os.getpid()))
    (foreign_cwd / "roy.pid").write_text(str(os.getpid()))
    (base / "roy.pid").write_text(str(os.getpid()))
    stopped = []
    result = roy_worker.stop_orphans(
        work_root=str(tmp_path),
        dirprefix=str(tmp_path / "roy-"),
        base_dir=str(base),
        stopper=lambda pid: stopped.append(pid) or "terminated",
        alive=lambda pid: True,
        matches=lambda pid, directory, **kw: Path(directory).name == "roy-own",
    )
    assert result == ["roy-own"] and stopped == [os.getpid()]
    assert (own / roy_worker.FINISH_MARKER).exists()
    assert (foreign_cwd / roy_worker.FINISH_MARKER).exists()
    assert not (base / roy_worker.FINISH_MARKER).exists()


def test_api_heartbeat_complete_fail_paths_and_fencing_epoch():
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")
    api = RoyApi("http://test", "tok", node_name="chi1", client=client)
    import asyncio

    asyncio.run(api.heartbeat("j1", lease_epoch=7, progress={"log_bytes": 10}))
    asyncio.run(api.complete("j1", lease_epoch=7, result={"outcome": "completed"}))
    asyncio.run(api.fail("j2", lease_epoch=8, reason="no_progress", result={"outcome": "failed"}))
    assert [path for _m, path, _b in seen] == [
        "/api/roy/jobs/j1/heartbeat",
        "/api/roy/jobs/j1/complete",
        "/api/roy/jobs/j2/fail",
    ]
    assert seen[0][2]["lease_epoch"] == 7
    assert "node" not in seen[0][2] and "progress" not in seen[0][2]  # контракт API строгий
    assert seen[1][2]["state"] == "done" and "node" not in seen[1][2]
    assert seen[2][2]["state"] == "failed" and seen[2][2]["result"]["reason"] == "no_progress"


def test_launch_uses_roy_pid_file_and_new_session(tmp_path):
    roy = tmp_path / "roy"
    roy.write_text(
        "#!/bin/bash\n"
        "d=$(dirname \"$ROY_PID_FILE\")\n"
        "cd \"$d\" || exit 3\n"
        "sleep 30 >/dev/null 2>&1 &\n"
        "printf '%s\\n' \"$!\" > \"$ROY_PID_FILE\"\n",
        encoding="utf-8",
    )
    roy.chmod(0o755)
    cfg = config(tmp_path, roy_bin=str(roy), use_cgroups=False)
    directory = tmp_path / "roy-agent"
    directory.mkdir()
    prompt = tmp_path / "p.prompt"
    prompt.write_text("x")
    job = ActiveJob(
        job_id="abcabcab",
        title="t",
        zone="swarmdeck",
        model=None,
        role="",
        original_prompt="x",
        agent_name="agent",
        agent_dir=directory,
        prompt_file=prompt,
        log_file=directory / "agent.log",
        report_file=directory / "REPORT.md",
        pid_file=directory / "roy.pid",
    )
    worker = Worker(cfg, api=FakeApi([]))
    pid, cgroup = worker._launch(job)
    try:
        assert pid is not None and cgroup is False
        assert roy_worker.pid_matches(pid, directory)
        assert (directory / "roy.pid").read_text().strip() == str(pid)
    finally:
        if pid is not None:
            roy_worker.stop_process_group(pid, timeout_sec=3)


def _active_job(tmp_path: Path, job_id: str = "aaaa1111", **kw) -> ActiveJob:
    directory = tmp_path / f"roy-job-{job_id}"
    directory.mkdir(parents=True, exist_ok=True)
    base = dict(
        job_id=job_id,
        title="t",
        zone="swarmdeck",
        model=None,
        role="",
        original_prompt="исходная задача",
        agent_name=f"job-{job_id}",
        agent_dir=directory,
        prompt_file=directory / "p.prompt",
        log_file=directory / "agent.log",
        report_file=directory / "REPORT.md",
        pid_file=directory / "roy.pid",
        pid=os.getpid(),
        started_at=time.time(),
        last_progress_at=time.time(),
        last_log_size=0,
        last_log_mtime=0.0,
    )
    base.update(kw)
    return ActiveJob(**base)


def test_slow_launch_does_not_block_heartbeat_of_other_jobs(tmp_path, monkeypatch):
    roy = tmp_path / "roy"
    roy.write_text("#!/bin/bash\n")
    cfg = config(tmp_path, roy_bin=str(roy), heartbeat_sec=5, stale_sec=3600)
    job = {"job_id": "bbbb2222", "title": "new", "zone": "swarmdeck", "prompt": "p", "lease_epoch": 1}

    class Api(FakeApi):
        async def heartbeat(self, job_id, *, lease_epoch, progress=None):
            self.calls.append(("heartbeat", job_id, time.monotonic()))

    api = Api([job])
    events = {"launch_start": 0.0, "launch_end": 0.0}

    def launcher(active: ActiveJob):
        events["launch_start"] = time.monotonic()
        time.sleep(0.5)
        active.agent_dir.mkdir(parents=True, exist_ok=True)
        active.log_file.write_text("step\n", encoding="utf-8")
        events["launch_end"] = time.monotonic()
        return os.getpid(), False

    running = _active_job(tmp_path, "aaaa1111")
    worker = Worker(
        cfg,
        api=api,
        limits=WorkerLimits(ram_per_agent_mb=512, ram_reserve_mb=128),
        snapshotter=lambda: snapshot(),
        launcher=launcher,
    )
    worker.active[running.job_id] = running
    monkeypatch.setattr(roy_worker, "pid_alive", lambda pid: True)
    monkeypatch.setattr(roy_worker, "pid_matches", lambda pid, directory: True)
    asyncio.run(worker.tick())

    beats = [call for call in api.calls if call[0] == "heartbeat" and call[1] == running.job_id]
    assert beats, "heartbeat живой задачи не отправлен"
    assert beats[0][2] < events["launch_end"], "heartbeat ждал медленный launcher"
    assert events["launch_end"] - events["launch_start"] >= 0.4


def test_three_heartbeat_errors_stop_job_as_lease_unreachable(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    job = _active_job(tmp_path, "cccc3333", lease_epoch=3)
    stopped = []

    class Api(FakeApi):
        def __init__(self):
            super().__init__([])
            self.fail_reasons = []

        async def heartbeat(self, job_id, *, lease_epoch, progress=None):
            raise RoyApiError(500, "internal")

        async def fail(self, job_id, *, lease_epoch, reason, result=None):
            self.fail_reasons.append(reason)

    api = Api()
    worker = Worker(
        cfg,
        api=api,
        limits=WorkerLimits(ram_per_agent_mb=512, ram_reserve_mb=128),
        snapshotter=lambda: snapshot(),
        stopper=lambda pid: stopped.append(pid) or "terminated",
    )
    worker.active[job.job_id] = job
    monkeypatch.setattr(roy_worker, "pid_alive", lambda pid: True)
    monkeypatch.setattr(roy_worker, "pid_matches", lambda pid, directory: True)

    for _ in range(3):
        asyncio.run(worker._heartbeat(api, job))

    assert job.job_id not in worker.active
    assert api.fail_reasons == ["lease_unreachable"]
    assert stopped == [os.getpid()]
    assert (job.agent_dir / roy_worker.FINISH_MARKER).exists()


def test_recover_adopts_live_job_and_stops_only_confirmed_orphans(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    live = _active_job(tmp_path, "dddd4444", lease_epoch=9)
    live.agent_dir = tmp_path / "roy-live-dddd4444"
    live.agent_dir.mkdir()
    live.pid_file = live.agent_dir / "roy.pid"
    live.log_file = live.agent_dir / "agent.log"
    live.report_file = live.agent_dir / "REPORT.md"
    live.prompt_file = live.agent_dir / "p.prompt"
    live.log_file.write_text("progress\n", encoding="utf-8")
    live.pid_file.write_text(str(os.getpid()))
    roy_worker.write_job_manifest(live)

    orphan_dir = tmp_path / "roy-orphan-eeee5555"
    orphan_dir.mkdir()
    (orphan_dir / "roy.pid").write_text(str(os.getpid()))

    stopped = []

    class Api(FakeApi):
        async def node_jobs(self):
            return []

        async def heartbeat(self, job_id, *, lease_epoch, progress=None):
            self.calls.append(("heartbeat", job_id, lease_epoch))

    api = Api([])
    worker = Worker(
        cfg,
        api=api,
        limits=WorkerLimits(ram_per_agent_mb=512, ram_reserve_mb=128),
        snapshotter=lambda: snapshot(),
        stopper=lambda pid: stopped.append(pid) or "terminated",
    )
    monkeypatch.setattr(roy_worker, "pid_alive", lambda pid: True)
    monkeypatch.setattr(roy_worker, "pid_matches", lambda pid, directory: True)
    result = asyncio.run(worker.recover(api))

    assert result["adopted"] == ["roy-live-dddd4444"]
    assert "dddd4444" in worker.active
    assert ("heartbeat", "dddd4444", 9) in api.calls
    assert stopped == [os.getpid()]  # только подтверждённый сирота
    assert (orphan_dir / roy_worker.FINISH_MARKER).exists()


def test_worker_writes_steer_jsonl_for_agent_dir(tmp_path):
    cfg = config(tmp_path)
    job = _active_job(tmp_path, "ffff6666")
    job.agent_dir.mkdir(parents=True, exist_ok=True)

    class Api(FakeApi):
        def __init__(self):
            super().__init__([])
            self.pending = ["не ходи на форум", "проверь Reddit"]

        async def take_steer(self, job_id):
            return self.pending.pop(0) if self.pending else None

    api = Api()
    worker = Worker(
        cfg,
        api=api,
        limits=WorkerLimits(ram_per_agent_mb=512, ram_reserve_mb=128),
        snapshotter=lambda: snapshot(),
    )
    worker.active[job.job_id] = job
    asyncio.run(worker._poll_steers(api))
    asyncio.run(worker._poll_steers(api))
    asyncio.run(worker._poll_steers(api))

    path = job.agent_dir / roy_worker.STEER_FILE
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [line["text"] for line in lines] == ["не ходи на форум", "проверь Reddit"]
    assert all(line["job_id"] == job.job_id for line in lines)
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert job.steer_count == 2


def test_roy_timeout_is_optional_and_defaults_to_zero(tmp_path):
    assert config(tmp_path).roy_timeout == "0"
    assert config(tmp_path, roy_timeout="9000").roy_timeout == "9000"


def test_recover_adopts_job_listed_by_master_without_manifest(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    directory = tmp_path / "roy-live-gggg7777"
    directory.mkdir()
    (directory / "roy.pid").write_text(str(os.getpid()))

    class Api(FakeApi):
        async def node_jobs(self):
            return [
                {
                    "job_id": "gggg7777",
                    "title": "t",
                    "zone": "swarmdeck",
                    "agent_name": "roy-live-gggg7777",
                    "prompt": "p",
                    "lease_epoch": 4,
                }
            ]

        async def heartbeat(self, job_id, *, lease_epoch, progress=None):
            self.calls.append(("heartbeat", job_id, lease_epoch))

    api = Api([])
    worker = Worker(
        cfg,
        api=api,
        limits=WorkerLimits(ram_per_agent_mb=512, ram_reserve_mb=128),
        snapshotter=lambda: snapshot(),
        stopper=lambda pid: "terminated",
    )
    monkeypatch.setattr(roy_worker, "pid_alive", lambda pid: True)
    monkeypatch.setattr(roy_worker, "pid_matches", lambda pid, d: True)
    result = asyncio.run(worker.recover(api))

    assert result["adopted"] == ["roy-live-gggg7777"]
    assert "gggg7777" in worker.active
    assert ("heartbeat", "gggg7777", 4) in api.calls
    assert roy_worker.read_job_manifest(directory)["job_id"] == "gggg7777"


def test_heartbeat_failures_are_consecutive_and_reset_on_success(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    job = _active_job(tmp_path, "hhhh8888", lease_epoch=2)

    class Api(FakeApi):
        def __init__(self):
            super().__init__([])
            self.mode = "fail"
            self.fail_reasons = []

        async def heartbeat(self, job_id, *, lease_epoch, progress=None):
            if self.mode == "fail":
                raise RoyApiError(503, "unavailable")

        async def fail(self, job_id, *, lease_epoch, reason, result=None):
            self.fail_reasons.append(reason)

    api = Api()
    worker = Worker(
        cfg,
        api=api,
        limits=WorkerLimits(ram_per_agent_mb=512, ram_reserve_mb=128),
        snapshotter=lambda: snapshot(),
        stopper=lambda pid: "terminated",
    )
    worker.active[job.job_id] = job
    monkeypatch.setattr(roy_worker, "pid_alive", lambda pid: True)
    monkeypatch.setattr(roy_worker, "pid_matches", lambda pid, directory: True)

    asyncio.run(worker._heartbeat(api, job))
    asyncio.run(worker._heartbeat(api, job))
    assert job.heartbeat_failures == 2
    api.mode = "ok"
    asyncio.run(worker._heartbeat(api, job))
    assert job.heartbeat_failures == 0
    api.mode = "fail"
    asyncio.run(worker._heartbeat(api, job))
    asyncio.run(worker._heartbeat(api, job))
    assert job.job_id in worker.active
    asyncio.run(worker._heartbeat(api, job))
    assert job.job_id not in worker.active
    assert api.fail_reasons == ["lease_unreachable"]


def test_recover_keeps_live_agent_when_master_is_unavailable(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    live = _active_job(tmp_path, "iiii9999", lease_epoch=6)
    live.agent_dir = tmp_path / "roy-live-iiii9999"
    live.agent_dir.mkdir()
    live.pid_file = live.agent_dir / "roy.pid"
    live.log_file = live.agent_dir / "agent.log"
    live.report_file = live.agent_dir / "REPORT.md"
    live.prompt_file = live.agent_dir / "p.prompt"
    live.log_file.write_text("progress\n", encoding="utf-8")
    live.pid_file.write_text(str(os.getpid()))
    roy_worker.write_job_manifest(live)
    stopped = []

    class Api(FakeApi):
        async def node_jobs(self):
            raise RoyApiError(503, "down")

        async def heartbeat(self, job_id, *, lease_epoch, progress=None):
            self.calls.append(("heartbeat", job_id, lease_epoch))

    api = Api([])
    worker = Worker(
        cfg,
        api=api,
        limits=WorkerLimits(ram_per_agent_mb=512, ram_reserve_mb=128),
        snapshotter=lambda: snapshot(),
        stopper=lambda pid: stopped.append(pid) or "terminated",
    )
    monkeypatch.setattr(roy_worker, "pid_alive", lambda pid: True)
    monkeypatch.setattr(roy_worker, "pid_matches", lambda pid, directory: True)
    result = asyncio.run(worker.recover(api))

    assert result["adopted"] == ["roy-live-iiii9999"]
    assert stopped == []
    assert "iiii9999" in worker.active
    assert ("heartbeat", "iiii9999", 6) in api.calls


def test_read_steers_roundtrip_ignores_bad_lines(tmp_path):
    directory = tmp_path / "roy-agent"
    directory.mkdir()
    roy_worker.write_steer(directory, "первое", job_id="jjjj0000", at=1.0)
    roy_worker.write_steer(directory, "второе", job_id="jjjj0000", at=2.0)
    with (directory / roy_worker.STEER_FILE).open("a", encoding="utf-8") as handle:
        handle.write("не json\n")

    items = roy_worker.read_steers(directory)

    assert [item["text"] for item in items] == ["первое", "второе"]
    assert all(item["kind"] == "steer" and item["job_id"] == "jjjj0000" for item in items)


# ---- режим «мышления»: задача → окружение лаунчера -----------------------------------------


def test_reasoning_config_defaults_to_high_and_rejects_unknown(tmp_path):
    assert config(tmp_path).reasoning_default == "high"
    assert config(tmp_path, reasoning_default="max").reasoning_default == "max"
    with pytest.raises(WorkerError):
        config(tmp_path, reasoning_default="турбо")


def test_job_manifest_carries_reasoning(tmp_path):
    """Манифест переживает рестарт воркера: без варианта adopt потерял бы настройку."""
    job = ActiveJob(
        job_id="j-reason", title="t", zone="swarmdeck", model="ds/m", role="coder",
        original_prompt="p", agent_name="roy-r", agent_dir=tmp_path, prompt_file=tmp_path / "p.txt",
        log_file=tmp_path / "agent.log", report_file=tmp_path / "REPORT.md", pid_file=tmp_path / "roy.pid",
        reasoning="max",
    )
    roy_worker.write_job_manifest(job)
    assert roy_worker.read_job_manifest(tmp_path)["reasoning"] == "max"
