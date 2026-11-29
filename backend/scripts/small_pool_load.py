"""L10-SMALL-POOL: нагрузочный прогон приёмки — 30 малых агентов + 2 roy в одном процессе, без OOM.

Запуск: PYTHONPATH=. python scripts/small_pool_load.py
Работа агентов — память + асинхронные шаги (без сети и модели); допуск пула — по реальному /proc.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time

from swarmdeck.services.small_pool import PoolConfig, SmallAgentPool, read_host_sample

MiB = 1024 * 1024
SMALL_COUNT = 60
ROY_COUNT = 2
SMALL_PAYLOAD_MIB = 8
ROY_PAYLOAD_MIB = 32
SMALL_SECONDS = 2.0
ROY_SECONDS = 3.0
RSS_GROWTH_LIMIT_MIB = 400
DEADLINE_SECONDS = 120.0


async def main() -> int:
    cfg = PoolConfig(
        small_max=30,
        roy_reserve=2,
        small_ram_bytes=32 * MiB,
        roy_ram_bytes=128 * MiB,
        ram_floor_bytes=256 * MiB,
        tick_seconds=0.2,
        log_every_seconds=5.0,
    )
    pool = SmallAgentPool(cfg)
    await pool.start()
    rss_before = read_host_sample().process_rss_bytes or 0
    peak = {"small": 0, "roy": 0, "rss": rss_before}
    live = {"small": 0, "roy": 0}
    overlap: list[int] = []
    stop_monitor = asyncio.Event()

    def work(kind: str, payload_mib: int, seconds: float, index: int):
        async def run() -> str:
            live[kind] += 1
            peak[kind] = max(peak[kind], live[kind])
            if kind == "roy":
                overlap.append(live["small"])
            ballast = bytearray(payload_mib * MiB)
            for offset in range(0, len(ballast), 4096):
                ballast[offset] = 1
            try:
                steps = 20
                for _ in range(steps):
                    await asyncio.sleep(seconds / steps)
                return f"{kind}-{index}"
            finally:
                live[kind] -= 1
                del ballast

        return run

    async def monitor() -> None:
        while not stop_monitor.is_set():
            rss = read_host_sample().process_rss_bytes or 0
            peak["rss"] = max(peak["rss"], rss)
            await asyncio.sleep(0.2)

    watcher = asyncio.create_task(monitor())
    started = time.monotonic()
    futures = [pool.submit("small", work("small", SMALL_PAYLOAD_MIB, SMALL_SECONDS, i), name=f"small-{i}") for i in range(SMALL_COUNT)]
    futures += [pool.submit("roy", work("roy", ROY_PAYLOAD_MIB, ROY_SECONDS, i), name=f"roy-{i}") for i in range(ROY_COUNT)]
    timed_out = False
    try:
        results = await asyncio.wait_for(asyncio.gather(*futures), timeout=DEADLINE_SECONDS)
    except TimeoutError:
        timed_out = True
        results = []
    stop_monitor.set()
    await watcher
    elapsed = time.monotonic() - started
    m = pool.metrics()
    await pool.aclose()

    checks = {
        "completed_before_deadline": not timed_out,
        "all_finished": len(results) == SMALL_COUNT + ROY_COUNT,
        "small_cap_respected": peak["small"] <= 30,
        "small_pool_used": peak["small"] >= 25,
        "roy_both_ran": peak["roy"] == ROY_COUNT,
        "roy_not_starved_by_small": bool(overlap) and max(overlap) > 0,
        "no_rejections": m["rejected"] == 0,
        "pool_drained": m["running"] == 0 and m["queued"] == 0,
        "rss_growth_bounded_mib": (peak["rss"] - rss_before) / MiB < RSS_GROWTH_LIMIT_MIB,
    }
    summary = {
        "submitted": SMALL_COUNT + ROY_COUNT,
        "finished": m["finished"],
        "failed": m["failed"],
        "timed_out": timed_out,
        "queued_at_end": m["queued"],
        "host_load1": m["load1"],
        "host_cpu_count": m["cpu_count"],
        "host_ram_available_mib": None if m["ram_available_bytes"] is None else round(m["ram_available_bytes"] / MiB, 1),
        "peak_running_small": peak["small"],
        "peak_running_roy": peak["roy"],
        "roy_started_while_small_running": max(overlap) if overlap else 0,
        "peak_rss_mib": round(peak["rss"] / MiB, 1),
        "rss_growth_mib": round((peak["rss"] - rss_before) / MiB, 1),
        "wait_p50_ms": m["wait_p50_ms"],
        "wait_p95_ms": m["wait_p95_ms"],
        "elapsed_seconds": round(elapsed, 2),
        "checks": checks,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    ok = all(checks.values())
    print("LOAD verdict:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
