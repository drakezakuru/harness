"""L10-SMALL-POOL: пул малых агентов — границы конфига, FIFO, резерв roy, допуск по ресурсам, метрики."""

import asyncio

import pytest

from swarmdeck.services.small_pool import (
    DEFAULT_SMALL_MAX,
    HostSample,
    PoolConfig,
    SmallAgentPool,
    percentile,
    read_host_sample,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError

MiB = 1024 * 1024


def sample(ram=8 * 1024 * MiB, load=0.1, cpus=4, rss=100 * MiB):
    return HostSample(
        ram_available_bytes=ram, ram_total_bytes=16 * 1024 * MiB, load1=load, cpu_count=cpus, process_rss_bytes=rss
    )


def generous_config(**kw):
    base = dict(small_ram_bytes=1 * MiB, roy_ram_bytes=2 * MiB, ram_floor_bytes=1 * MiB, tick_seconds=0.01)
    base.update(kw)
    return PoolConfig(**base)


class Probe:
    def __init__(self, s=None):
        self.s = s if s is not None else sample()

    def __call__(self):
        return self.s


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def blocked_work(started, release, name, result=None):
    async def work():
        started.append(name)
        await release.wait()
        return result if result is not None else name

    return work


async def drain():
    for _ in range(20):
        await asyncio.sleep(0)


# ---- конфиг: SMALL_AGENTS_MAX по умолчанию 30, границы 1..64 -----------------------------------------


def test_config_defaults_and_bounds():
    assert PoolConfig().small_max == DEFAULT_SMALL_MAX == 30
    assert PoolConfig(small_max=1).small_max == 1
    assert PoolConfig(small_max=64).small_max == 64
    for bad in (0, 65, -1, "30", 30.0, True, None):
        with pytest.raises(SwarmError) as exc:
            PoolConfig(small_max=bad)
        assert exc.value.code is ErrorCode.validation_error


def test_config_validates_reserve_and_estimates():
    for bad in (-1, 65, "2", True):
        with pytest.raises(SwarmError):
            PoolConfig(roy_reserve=bad)
    with pytest.raises(SwarmError):
        PoolConfig(small_ram_bytes=0)
    with pytest.raises(SwarmError):
        PoolConfig(roy_ram_bytes=-5)
    with pytest.raises(SwarmError):
        PoolConfig(max_queued=0)
    assert PoolConfig(roy_reserve=0).total_slots == 30
    assert PoolConfig(small_max=30, roy_reserve=2).total_slots == 32


def test_percentile_nearest_rank_and_empty():
    assert percentile([], 50) is None
    assert percentile([10.0], 95) == 10.0
    assert percentile([1.0, 2.0, 3.0, 4.0], 50) == 2.0
    assert percentile([1.0, 2.0, 3.0, 4.0], 95) == 4.0
    assert percentile([5.0, 1.0, 3.0], 50) == 3.0


def test_host_sample_reads_proc():
    s = read_host_sample()
    assert s.ram_available_bytes is None or s.ram_available_bytes > 0
    assert s.cpu_count >= 1
    assert s.load1 is None or s.load1 >= 0


# ---- FIFO: освободившийся слот берёт самую старую задачу ----------------------------------------------


async def test_fifo_oldest_takes_freed_slot():
    started = []
    releases = {name: asyncio.Event() for name in ("A", "B", "C")}
    pool = SmallAgentPool(generous_config(small_max=1), probe=Probe())
    first = pool.submit("small", blocked_work(started, releases["A"], "A"))
    await drain()
    assert started == ["A"]
    second = pool.submit("small", blocked_work(started, releases["B"], "B"))
    third = pool.submit("small", blocked_work(started, releases["C"], "C"))
    await drain()
    assert started == ["A"] and pool.metrics()["queued"] == 2
    releases["A"].set()
    assert await first == "A"
    await drain()
    assert started == ["A", "B"]
    releases["B"].set()
    assert await second == "B"
    await drain()
    assert started == ["A", "B", "C"]
    releases["C"].set()
    assert await third == "C"
    await pool.aclose()


async def test_no_starvation_under_continuous_new_submissions():
    started = []
    release = asyncio.Event()
    pool = SmallAgentPool(generous_config(small_max=1), probe=Probe())
    holder = pool.submit("small", blocked_work(started, release, "holder"))
    await drain()
    oldest = pool.submit("small", blocked_work(started, release, "oldest"))
    for i in range(10):
        pool.submit("small", blocked_work(started, release, f"fresh-{i}"))
    await drain()
    release.set()
    await holder
    await drain()
    assert started[1] == "oldest"
    assert await oldest == "oldest"
    await pool.aclose()


# ---- резерв roy: слоты и память, без вытеснения -------------------------------------------------------


async def test_roy_reserve_slots_not_taken_by_small():
    started = []
    release = asyncio.Event()
    pool = SmallAgentPool(generous_config(small_max=2, roy_reserve=1), probe=Probe())
    smalls = [pool.submit("small", blocked_work(started, release, f"s{i}")) for i in range(3)]
    await drain()
    assert started == ["s0", "s1"] and pool.metrics()["queued"] == 1
    roy = pool.submit("roy", blocked_work(started, release, "roy"))
    await drain()
    assert "roy" in started
    m = pool.metrics()
    assert m["running"] == 3 and m["running_small"] == 2 and m["running_roy"] == 1
    release.set()
    await asyncio.gather(*smalls, roy)
    await drain()
    assert started[-1] == "s2"
    await pool.aclose()


async def test_roy_not_preempted_by_small_flood():
    started = []
    roy_done = asyncio.Event()
    release = asyncio.Event()

    async def roy_work():
        started.append("roy")
        await roy_done.wait()
        return "roy"

    pool = SmallAgentPool(generous_config(small_max=2, roy_reserve=2), probe=Probe())
    roy = pool.submit("roy", roy_work)
    await drain()
    smalls = [pool.submit("small", blocked_work(started, release, f"s{i}")) for i in range(8)]
    await drain()
    assert pool.metrics()["running_roy"] == 1
    assert not roy.done()
    release.set()
    await asyncio.gather(*smalls)
    assert not roy.done()
    roy_done.set()
    assert await roy == "roy"
    await pool.aclose()


async def test_queued_small_does_not_block_roy_from_reserve():
    started = []
    release = asyncio.Event()
    pool = SmallAgentPool(generous_config(small_max=1, roy_reserve=1), probe=Probe())
    holder = pool.submit("small", blocked_work(started, release, "holder"))
    await drain()
    older_small = pool.submit("small", blocked_work(started, release, "older-small"))
    roy = pool.submit("roy", blocked_work(started, release, "roy"))
    await drain()
    assert started == ["holder", "roy"]
    assert pool.metrics()["queued"] == 1
    release.set()
    await asyncio.gather(holder, older_small, roy)
    await pool.aclose()


async def test_small_must_leave_memory_for_unstarted_roy():
    probe = Probe(sample(ram=200 * MiB))
    cfg = generous_config(small_max=4, roy_reserve=2, small_ram_bytes=10 * MiB, roy_ram_bytes=100 * MiB, ram_floor_bytes=50 * MiB)
    pool = SmallAgentPool(cfg, probe=probe)
    started = []
    release = asyncio.Event()
    fut = pool.submit("small", blocked_work(started, release, "s"))
    await drain()
    assert started == []
    probe.s = sample(ram=260 * MiB)
    pool.submit("small", blocked_work(started, release, "trigger"))
    await drain()
    assert started == ["s", "trigger"]
    release.set()
    await fut
    await pool.aclose()


async def test_roy_memory_reserve_shrinks_when_roy_running():
    probe = Probe(sample(ram=200 * MiB))
    cfg = generous_config(small_max=4, roy_reserve=2, small_ram_bytes=10 * MiB, roy_ram_bytes=100 * MiB, ram_floor_bytes=50 * MiB)
    pool = SmallAgentPool(cfg, probe=probe)
    started = []
    release = asyncio.Event()
    roy = pool.submit("roy", blocked_work(started, release, "roy"))
    await drain()
    assert started == ["roy"]
    small = pool.submit("small", blocked_work(started, release, "s"))
    await drain()
    assert started == ["roy", "s"]
    release.set()
    await asyncio.gather(roy, small)
    await pool.aclose()


# ---- допуск по ресурсам, а не по вере ------------------------------------------------------------------


async def test_low_ram_keeps_tasks_queued_until_measured_free():
    probe = Probe(sample(ram=2 * MiB))
    pool = SmallAgentPool(generous_config(), probe=probe)
    started = []
    release = asyncio.Event()
    fut = pool.submit("small", blocked_work(started, release, "s"))
    await drain()
    assert started == [] and pool.metrics()["running"] == 0 and pool.metrics()["queued"] == 1
    probe.s = sample(ram=8 * 1024 * MiB)
    await pool.start()
    await asyncio.sleep(0.05)
    assert started == ["s"]
    release.set()
    await fut
    await pool.aclose()


async def test_unknown_metrics_close_admission():
    unknown = HostSample(ram_available_bytes=None, ram_total_bytes=None, load1=None, cpu_count=4, process_rss_bytes=None)
    pool = SmallAgentPool(generous_config(), probe=Probe(unknown))
    started = []
    release = asyncio.Event()
    pool.submit("small", blocked_work(started, release, "s"))
    pool.submit("roy", blocked_work(started, release, "r"))
    await drain()
    assert started == [] and pool.metrics()["queued"] == 2
    release.set()
    await pool.aclose()


async def test_cpu_load_gates_small_but_not_roy():
    probe = Probe(sample(load=8.0, cpus=2))
    pool = SmallAgentPool(generous_config(max_load_per_cpu=0.9), probe=probe)
    started = []
    release = asyncio.Event()
    pool.submit("small", blocked_work(started, release, "s"))
    roy = pool.submit("roy", blocked_work(started, release, "r"))
    await drain()
    assert started == ["r"]
    probe.s = sample(load=0.1, cpus=2)
    pool.submit("small", blocked_work(started, release, "s2"))
    await drain()
    assert "s" in started
    release.set()
    await roy
    await pool.aclose()


# ---- отказы, итоги, метрики ----------------------------------------------------------------------------


async def test_queue_overflow_rejects_and_counts():
    pool = SmallAgentPool(generous_config(small_max=1, max_queued=1), probe=Probe())
    release = asyncio.Event()
    started = []
    running = pool.submit("small", blocked_work(started, release, "run"))
    await drain()
    queued = pool.submit("small", blocked_work(started, release, "q"))
    with pytest.raises(SwarmError) as exc:
        pool.submit("small", blocked_work(started, release, "overflow"))
    assert exc.value.code is ErrorCode.resource_wait
    m = pool.metrics()
    assert m["rejected"] == 1 and m["queued"] == 1 and m["running"] == 1
    release.set()
    await asyncio.gather(running, queued)
    await pool.aclose()


async def test_invalid_kind_rejected_without_counter():
    pool = SmallAgentPool(generous_config(), probe=Probe())
    with pytest.raises(SwarmError) as exc:
        pool.submit("huge", lambda: asyncio.sleep(0))
    assert exc.value.code is ErrorCode.validation_error
    assert pool.metrics()["rejected"] == 0
    await pool.aclose()


async def test_work_result_and_failure_propagate_pool_survives():
    pool = SmallAgentPool(generous_config(), probe=Probe())

    async def ok():
        return 42

    async def boom():
        raise RuntimeError("сбой задачи")

    assert await pool.submit("small", ok) == 42
    with pytest.raises(RuntimeError, match="сбой задачи"):
        await pool.submit("small", boom)
    assert await pool.submit("small", ok) == 42
    m = pool.metrics()
    assert m["finished"] == 2 and m["failed"] == 1
    await pool.aclose()


async def test_wait_percentiles_use_injected_clock():
    clock = Clock()
    pool = SmallAgentPool(generous_config(small_max=1), probe=Probe(), clock=clock)
    release = asyncio.Event()
    started = []
    holder = pool.submit("small", blocked_work(started, release, "h"))
    await drain()
    waits = []
    for i in range(4):
        clock.t += 1.0
        waits.append(pool.submit("small", blocked_work(started, release, f"w{i}")))
    clock.t += 1.0
    release.set()
    await holder
    for fut in waits:
        await fut
        await drain()
    m = pool.metrics()
    assert m["wait_p50_ms"] == 2000.0
    assert m["wait_p95_ms"] == 4000.0
    await pool.aclose()


async def test_metrics_shape_and_ram_visibility():
    pool = SmallAgentPool(generous_config(), probe=Probe(sample(ram=1234 * MiB, rss=77 * MiB)))
    m = pool.metrics()
    for key in (
        "running", "running_small", "running_roy", "queued", "rejected",
        "wait_p50_ms", "wait_p95_ms", "ram_available_bytes", "process_rss_bytes", "small_max", "roy_reserve",
    ):
        assert key in m
    assert m["ram_available_bytes"] == 1234 * MiB and m["process_rss_bytes"] == 77 * MiB
    assert m["wait_p50_ms"] is None and m["wait_p95_ms"] is None
    await pool.aclose()


async def test_metrics_survives_broken_probe():
    def broken():
        raise OSError("/proc недоступен")

    pool = SmallAgentPool(generous_config(), probe=broken)
    m = pool.metrics()
    assert m["ram_available_bytes"] is None and m["running"] == 0
    await pool.aclose()


async def test_aclose_cancels_running_and_queued():
    pool = SmallAgentPool(generous_config(small_max=1), probe=Probe())
    started = []
    release = asyncio.Event()
    running = pool.submit("small", blocked_work(started, release, "run"))
    await drain()
    queued = pool.submit("small", blocked_work(started, release, "q"))
    await pool.aclose()
    assert running.cancelled() and queued.cancelled()
    assert pool.metrics()["running"] == 0 and pool.metrics()["queued"] == 0
    with pytest.raises(SwarmError):
        pool.submit("small", blocked_work(started, release, "late"))


# ---- нагрузочный сценарий приёмки: 30 малых + 2 roy в одном процессе -----------------------------------


async def test_load_30_small_plus_2_roy_no_oom():
    cfg = PoolConfig(
        small_max=30, roy_reserve=2,
        small_ram_bytes=4 * MiB, roy_ram_bytes=16 * MiB, ram_floor_bytes=64 * MiB,
        tick_seconds=0.01, log_every_seconds=3600,
    )
    pool = SmallAgentPool(cfg, probe=Probe())
    await pool.start()
    peak = {"small": 0, "roy": 0}
    live = {"small": 0, "roy": 0}
    roy_overlap = []

    def work(kind, payload_mib, seconds):
        async def run():
            live[kind] += 1
            peak[kind] = max(peak[kind], live[kind])
            if kind == "roy":
                roy_overlap.append(live["small"])
            ballast = bytearray(payload_mib * MiB)
            try:
                for _ in range(4):
                    await asyncio.sleep(seconds / 4)
                return len(ballast)
            finally:
                live[kind] -= 1
                del ballast

        return run

    futures = [pool.submit("small", work("small", 2, 0.2)) for _ in range(40)]
    futures += [pool.submit("roy", work("roy", 8, 0.4)) for _ in range(2)]
    results = await asyncio.gather(*futures)
    assert len(results) == 42
    assert peak["small"] <= 30 and peak["small"] >= 2
    assert peak["roy"] == 2
    assert max(roy_overlap) > 0
    m = pool.metrics()
    assert m["finished"] == 42 and m["rejected"] == 0 and m["running"] == 0 and m["queued"] == 0
    assert m["wait_p95_ms"] is not None
    await pool.aclose()
