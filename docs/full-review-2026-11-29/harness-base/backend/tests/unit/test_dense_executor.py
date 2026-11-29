"""In-process исполнитель лёгких задач (L8-DENSE): конкурентность, лимит модели, метрики.

Сеть и процессы не поднимаются: адаптер модели и обработчики — синтетические. PG не нужен.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from swarmdeck.runtime.dense import (
    DEFAULT_LIGHT_KIND,
    LIGHT_KINDS,
    RUNTIME_IN_PROCESS,
    RUNTIME_PROCESS,
    RUNTIMES,
    DenseError,
    InProcessExecutor,
    LightResult,
    LightSpec,
    ModelReply,
)


def test_runtime_constants_and_kinds():
    assert RUNTIMES == (RUNTIME_PROCESS, RUNTIME_IN_PROCESS)
    assert RUNTIME_PROCESS == "process"
    assert RUNTIME_IN_PROCESS == "in-process"
    assert DEFAULT_LIGHT_KIND in LIGHT_KINDS
    assert {"recon", "parse", "check", "review"} <= set(LIGHT_KINDS)


def test_executor_validates_limits():
    with pytest.raises(DenseError):
        InProcessExecutor(max_concurrent=0)
    with pytest.raises(DenseError):
        InProcessExecutor(model_concurrency=0)
    with pytest.raises(DenseError):
        InProcessExecutor(task_timeout_sec=0)


async def test_holds_60_concurrent_light_tasks_under_model_limit():
    """Приёмка: >= 50 одновременных лёгких задач на узел при лимите модели."""
    n = 60
    model_concurrency = 8
    release = asyncio.Event()
    model_active = 0

    async def model(spec: LightSpec) -> ModelReply:
        nonlocal model_active
        model_active += 1
        if model_active == model_concurrency:
            release.set()
        await release.wait()
        await asyncio.sleep(0)
        model_active -= 1
        return ModelReply(text="ok", tokens_in=10, tokens_out=5)

    executor = InProcessExecutor(
        max_concurrent=64, model_concurrency=model_concurrency, model_call=model
    )
    tasks = [
        executor.submit(LightSpec(job_id=f"job-{i}", prompt="разведай", kind="recon", model="m"))
        for i in range(n)
    ]
    results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)

    assert executor.peak_running >= 50
    assert executor.peak_running == n
    assert executor.peak_model_running <= model_concurrency
    assert all(isinstance(r, LightResult) for r in results)
    totals = executor.metrics.totals()
    assert totals["tasks"] == n
    assert totals["done"] == n
    assert totals["failed"] == 0
    assert totals["tokens_in"] == 10 * n
    assert totals["tokens_out"] == 5 * n
    for metric in executor.metrics.records:
        assert metric.job_id and metric.duration_sec >= 0
        assert metric.outcome == "done"
        assert metric.tokens_in == 10 and metric.tokens_out == 5


async def test_metrics_written_to_jsonl_file_0600(tmp_path):
    path = tmp_path / "light-metrics.jsonl"

    async def model(spec: LightSpec) -> ModelReply:
        return ModelReply(text="ответ", tokens_in=3, tokens_out=4)

    executor = InProcessExecutor(max_concurrent=4, model_call=model, metrics_path=path)
    await executor.submit(LightSpec(job_id="j1", prompt="x", model="m"))
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["job_id"] == "j1"
    assert record["tokens_in"] == 3 and record["tokens_out"] == 4
    assert record["outcome"] == "done"
    assert "duration_sec" in record and "started_at" in record
    assert oct(path.stat().st_mode & 0o777) == "0o600"


async def test_full_pool_rejects_and_unknown_kind_and_duplicate():
    gate = asyncio.Event()

    async def model(spec: LightSpec) -> ModelReply:
        await gate.wait()
        return ModelReply(text="ok")

    executor = InProcessExecutor(max_concurrent=2, model_call=model)
    t1 = executor.submit(LightSpec(job_id="a", prompt="x"))
    t2 = executor.submit(LightSpec(job_id="b", prompt="x"))
    await asyncio.sleep(0)
    assert executor.free_slots() == 0
    with pytest.raises(DenseError, match="executor_full"):
        executor.submit(LightSpec(job_id="c", prompt="x"))
    with pytest.raises(DenseError, match="unknown_kind"):
        executor.submit(LightSpec(job_id="d", prompt="x", kind="nope"))
    with pytest.raises(DenseError, match="duplicate_job"):
        executor.submit(LightSpec(job_id="a", prompt="x"))
    gate.set()
    await asyncio.gather(t1, t2)


async def test_model_kind_without_adapter_fails_explicitly():
    executor = InProcessExecutor(max_concurrent=4)
    result = await executor.submit(LightSpec(job_id="j", prompt="x", kind="model"))
    assert result is None
    metric = executor.metrics.for_job("j")
    assert metric is not None and metric.outcome == "failed"
    assert metric.reason == "no_model_adapter"


async def test_parse_and_check_handlers_work_without_model():
    executor = InProcessExecutor(max_concurrent=4)
    parsed = await executor.submit(LightSpec(job_id="p", prompt='{"a": 1}', kind="parse"))
    assert parsed is not None and parsed.data["json"] == {"a": 1}
    checked = await executor.submit(LightSpec(job_id="c", prompt="текст", kind="check"))
    assert checked is not None and checked.data["ok"] is True
    empty = await executor.submit(LightSpec(job_id="e", prompt="   ", kind="check"))
    assert empty is not None and empty.data["ok"] is False
    assert executor.metrics.totals()["done"] == 3


async def test_task_timeout_marks_failed():
    async def model(spec: LightSpec) -> ModelReply:
        await asyncio.sleep(5)
        return ModelReply(text="late")

    executor = InProcessExecutor(max_concurrent=2, model_call=model, task_timeout_sec=0.05)
    result = await executor.submit(LightSpec(job_id="slow", prompt="x"))
    assert result is None
    metric = executor.metrics.for_job("slow")
    assert metric is not None and metric.reason == "light_timeout"
    assert metric.outcome == "failed"


async def test_shutdown_cancels_running_tasks():
    gate = asyncio.Event()

    async def model(spec: LightSpec) -> ModelReply:
        await gate.wait()
        return ModelReply(text="ok")

    executor = InProcessExecutor(max_concurrent=4, model_call=model)
    tasks = [executor.submit(LightSpec(job_id=f"s{i}", prompt="x")) for i in range(3)]
    await asyncio.sleep(0)
    await executor.shutdown()
    assert all(t.cancelled() for t in tasks)
    assert executor.metrics.totals()["cancelled"] == 3
    assert executor.running == 0


async def test_handler_exception_is_contained_and_type_only_reason():
    async def boom(spec: LightSpec, call) -> LightResult:
        raise ValueError("секретное значение не должно попасть в метрику")

    executor = InProcessExecutor(max_concurrent=2, handlers={"boom": boom})
    result = await executor.submit(LightSpec(job_id="b", prompt="x", kind="boom"))
    assert result is None
    metric = executor.metrics.for_job("b")
    assert metric is not None and metric.reason == "ValueError"
    assert "секретное" not in json.dumps(metric.as_dict(), ensure_ascii=False)
