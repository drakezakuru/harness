"""Воркер в плотном режиме (L8-DENSE): маршрутизация runtime, declaration, recover, отмена.

Сеть и процессы не поднимаются: API — фейк, launcher — шпион, исполнитель — синтетический.
PG не нужен. Главное требование: лёгкая задача НИКОГДА не запускается процессом.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os

from swarmdeck.runtime.dense import InProcessExecutor, LightSpec, ModelReply
from swarmdeck.services import roy_worker
from swarmdeck.services.roy_worker import (
    ActiveJob,
    ResourceSnapshot,
    Worker,
    WorkerConfig,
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


class DenseFakeApi:
    def __init__(self, jobs):
        self.jobs = list(jobs)
        self.calls = []

    async def claim(self, payload):
        self.calls.append(("claim", payload))
        return self.jobs.pop(0) if self.jobs else None

    async def budget_check(self, job_id):
        self.calls.append(("budget_check", job_id))
        return {}

    async def report_usage(self, job_id, *, records):
        self.calls.append(("report_usage", job_id, records))

    async def heartbeat(self, job_id, *, lease_epoch, progress=None):
        self.calls.append(("heartbeat", job_id, lease_epoch))
        return {"job": {"job_id": job_id, "state": "running", "stop_epoch": 0}}

    async def complete(self, job_id, *, lease_epoch, result):
        self.calls.append(("complete", job_id, result))

    async def fail(self, job_id, *, lease_epoch, reason, result=None):
        self.calls.append(("fail", job_id, reason))

    async def node_jobs(self):
        return None

    async def close(self):
        pass


async def _model(spec: LightSpec) -> ModelReply:
    return ModelReply(text="готово", tokens_in=7, tokens_out=2)


def _light_job(job_id="light001", **kw):
    base = dict(
        job_id=job_id,
        title="разведка",
        zone="swarmdeck",
        prompt="разведай источник",
        runtime="in-process",
        light_kind="recon",
        lease_epoch=1,
        model="m",
    )
    base.update(kw)
    return base


async def test_light_job_runs_in_process_and_never_launches_process(tmp_path):
    cfg = config(tmp_path, light_slots=8)
    launched = []

    def launcher(active):
        launched.append(active.job_id)
        return os.getpid(), False

    api = DenseFakeApi([_light_job()])
    executor = InProcessExecutor(max_concurrent=8, model_call=_model)
    worker = Worker(cfg, api=api, snapshotter=lambda: snapshot(), launcher=launcher, executor=executor)

    await worker.tick()
    assert "light001" in worker.active
    assert worker.active["light001"].runtime == "in-process"
    assert launched == []  # лёгкая задача не запускалась процессом

    await asyncio.gather(*[j.light_task for j in worker.active.values() if j.light_task])
    await worker.tick()

    completed = [c for c in api.calls if c[0] == "complete"]
    assert completed and completed[0][1] == "light001"
    result = completed[0][2]
    assert result["runtime"] == "in-process"
    assert result["tokens_in"] == 7 and result["tokens_out"] == 2
    assert result["text"] == "готово"
    assert "light001" not in worker.active
    assert any(c[0] == "report_usage" for c in api.calls)
    assert launched == []


async def test_light_job_without_executor_fails_runtime_unsupported(tmp_path):
    cfg = config(tmp_path, light_slots=0)
    launched = []

    def launcher(active):
        launched.append(active.job_id)
        return os.getpid(), False

    api = DenseFakeApi([_light_job()])
    worker = Worker(cfg, api=api, snapshotter=lambda: snapshot(), launcher=launcher)
    assert worker.executor is None

    await worker.tick()
    failed = [c for c in api.calls if c[0] == "fail"]
    assert failed and failed[0][2] == "runtime_unsupported"
    assert launched == []
    assert "light001" not in worker.active


async def test_heavy_job_still_launches_process(tmp_path, monkeypatch):
    cfg = config(tmp_path, light_slots=8)
    launched = []

    def launcher(active):
        launched.append(active.job_id)
        active.agent_dir.mkdir(parents=True, exist_ok=True)
        active.log_file.write_text("x", encoding="utf-8")
        return os.getpid(), False

    job = _light_job(job_id="heavy001", runtime="process", light_kind=None)
    api = DenseFakeApi([job])
    executor = InProcessExecutor(max_concurrent=8, model_call=_model)
    worker = Worker(cfg, api=api, snapshotter=lambda: snapshot(), launcher=launcher, executor=executor)
    monkeypatch.setattr(roy_worker, "pid_alive", lambda pid: True)
    monkeypatch.setattr(roy_worker, "pid_matches", lambda pid, directory: True)

    await worker.tick()
    assert launched == ["heavy001"]
    assert worker.active["heavy001"].runtime == "process"


async def test_claim_payload_declares_light_slots(tmp_path):
    cfg = config(tmp_path, light_slots=50)
    api = DenseFakeApi([])
    executor = InProcessExecutor(max_concurrent=50, model_call=_model)
    worker = Worker(cfg, api=api, snapshotter=lambda: snapshot(), executor=executor)

    await worker.tick()
    claims = [c for c in api.calls if c[0] == "claim"]
    assert claims and claims[0][1].get("light_slots") == 50


async def test_drain_fills_multiple_light_jobs_in_one_tick(tmp_path):
    cfg = config(tmp_path, light_slots=8)
    jobs = [
        _light_job(job_id=f"drain{i:03d}", light_kind="check", prompt="текст")
        for i in range(5)
    ]
    api = DenseFakeApi(jobs)
    executor = InProcessExecutor(max_concurrent=8)  # check не требует модели
    worker = Worker(cfg, api=api, snapshotter=lambda: snapshot(), executor=executor)

    await worker.tick()
    assert len(worker.active) == 5
    assert all(j.runtime == "in-process" for j in worker.active.values())
    light_claims = [c for c in api.calls if c[0] == "claim" and c[1].get("runtime") == "in-process"]
    # основной claim берёт первую задачу, drain добирает остальные за один тик
    assert len(light_claims) >= 4


async def test_recover_requeues_light_manifest_after_restart(tmp_path):
    cfg = config(tmp_path, light_slots=8)
    directory = tmp_path / "roy-light-old"
    directory.mkdir()
    manifest = {"job_id": "lightold", "runtime": "in-process", "lease_epoch": 3, "prompt": "x"}
    (directory / roy_worker.JOB_MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
    api = DenseFakeApi([])
    executor = InProcessExecutor(max_concurrent=8, model_call=_model)
    worker = Worker(cfg, api=api, snapshotter=lambda: snapshot(), executor=executor)

    result = await worker.recover(api)
    assert "roy-light-old" in result["requeued"]
    failed = [c for c in api.calls if c[0] == "fail"]
    assert failed and failed[0][1] == "lightold" and failed[0][2] == "worker_restart"


async def test_light_job_cancelled_via_stop_epoch(tmp_path):
    cfg = config(tmp_path, light_slots=8)
    gate = asyncio.Event()

    async def slow_model(spec):
        await gate.wait()
        return ModelReply(text="ok")

    executor = InProcessExecutor(max_concurrent=8, model_call=slow_model)
    api = DenseFakeApi([])

    async def heartbeat(job_id, *, lease_epoch, progress=None):
        api.calls.append(("heartbeat", job_id, lease_epoch))
        return {"job": {"job_id": job_id, "state": "cancelled", "stop_epoch": 2}}

    api.heartbeat = heartbeat
    worker = Worker(cfg, api=api, snapshotter=lambda: snapshot(), executor=executor)
    directory = tmp_path / "roy-light-cancel"
    directory.mkdir()
    job = ActiveJob(
        job_id="lightcan",
        title="t",
        zone="swarmdeck",
        model="m",
        role="",
        original_prompt="p",
        agent_name="lightcan",
        agent_dir=directory,
        prompt_file=directory / "p.prompt",
        log_file=directory / "agent.log",
        report_file=directory / "REPORT.md",
        pid_file=directory / "roy.pid",
        stop_epoch=1,
        started_at=0.0,
        last_progress_at=0.0,
        last_heartbeat_at=0.0,
        runtime="in-process",
    )
    job.light_task = executor.submit(LightSpec(job_id="lightcan", prompt="x"))
    worker.active["lightcan"] = job
    await asyncio.sleep(0)

    await worker._heartbeats(api, now=10_000.0)
    with contextlib.suppress(asyncio.CancelledError):
        await job.light_task
    assert job.light_task.cancelled()
    assert "lightcan" not in worker.active
    gate.set()
    await executor.shutdown()


async def test_light_model_failure_reports_reason(tmp_path):
    cfg = config(tmp_path, light_slots=8)
    api = DenseFakeApi([_light_job(job_id="lightbad", light_kind="model")])
    executor = InProcessExecutor(max_concurrent=8)  # без адаптера модели
    worker = Worker(cfg, api=api, snapshotter=lambda: snapshot(), executor=executor)

    await worker.tick()
    await asyncio.gather(*[j.light_task for j in worker.active.values() if j.light_task])
    await worker.tick()
    failed = [c for c in api.calls if c[0] == "fail"]
    assert failed and failed[0][1] == "lightbad" and failed[0][2] == "no_model_adapter"
    assert "lightbad" not in worker.active
