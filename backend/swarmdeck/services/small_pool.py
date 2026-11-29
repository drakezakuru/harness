"""L10-SMALL-POOL: пул малых in-process агентов с очередью FIFO и допуском по ресурсам хоста.

Малые агенты (цикл `agents/loop.py` в процессе службы) занимают не больше `small_max` слотов
(умолчание 30, границы 1..64). Большие roy-задачи получают свой резерв `roy_reserve` слотов и
памяти: малые не могут занять резервные слоты и обязаны оставлять память под ещё не запущенных
roy-агентов, поэтому roy не вытесняется и не голодает.

Допуск — по измеренным ресурсам (`/proc/meminfo`, `/proc/loadavg`), а не по вере: неизвестная
метрика закрывает допуск («неизвестно» не равно «свободно», как в `services/resources.py`).
Очередь FIFO: освободившийся слот берёт самая старая задача, которой он доступен; roy-задача
проходит к резервному слоту мимо ожидающих малых — это не нарушение FIFO, а защита резерва.

Метрики (running/queued/rejected, p50/p95 ожидания, RAM) отдаются в `/healthz` и в журнал.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

log = logging.getLogger("swarmdeck.small_pool")

SMALL_MAX_RANGE = (1, 64)
DEFAULT_SMALL_MAX = 30
DEFAULT_ROY_RESERVE = 2
WAIT_SAMPLES = 512
KINDS = ("small", "roy")
_RETRY_AFTER_MS = 2000


def _invalid(name: str) -> SwarmError:
    return SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field=name, code="invalid")])


@dataclass(frozen=True)
class HostSample:
    """Измерение хоста. `None` — «не измерено», а не ноль и не «свободно»."""

    ram_available_bytes: int | None
    ram_total_bytes: int | None
    load1: float | None
    cpu_count: int
    process_rss_bytes: int | None


def read_host_sample() -> HostSample:
    """Чтение /proc без внешних зависимостей; сбой чтения даёт None-поля, допуск закроется."""
    ram_available = ram_total = rss = None
    load1 = None
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    ram_available = int(line.split()[1]) * 1024
                elif line.startswith("MemTotal:"):
                    ram_total = int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    try:
        with open("/proc/loadavg", encoding="ascii") as fh:
            load1 = float(fh.read().split()[0])
    except (OSError, ValueError, IndexError):
        pass
    try:
        with open("/proc/self/status", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    rss = int(line.split()[1]) * 1024
                    break
    except (OSError, ValueError, IndexError):
        pass
    return HostSample(
        ram_available_bytes=ram_available,
        ram_total_bytes=ram_total,
        load1=load1,
        cpu_count=os.cpu_count() or 1,
        process_rss_bytes=rss,
    )


@dataclass(frozen=True)
class PoolConfig:
    small_max: int = DEFAULT_SMALL_MAX
    roy_reserve: int = DEFAULT_ROY_RESERVE
    small_ram_bytes: int = 64 * 1024 * 1024
    roy_ram_bytes: int = 512 * 1024 * 1024
    ram_floor_bytes: int = 256 * 1024 * 1024
    max_load_per_cpu: float = 0.9
    max_queued: int = 1000
    tick_seconds: float = 0.5
    log_every_seconds: float = 30.0

    def __post_init__(self) -> None:
        if type(self.small_max) is not int or not SMALL_MAX_RANGE[0] <= self.small_max <= SMALL_MAX_RANGE[1]:
            raise _invalid("small_max")
        if type(self.roy_reserve) is not int or not 0 <= self.roy_reserve <= SMALL_MAX_RANGE[1]:
            raise _invalid("roy_reserve")
        for name in ("small_ram_bytes", "roy_ram_bytes"):
            if type(getattr(self, name)) is not int or getattr(self, name) < 1:
                raise _invalid(name)
        if type(self.ram_floor_bytes) is not int or self.ram_floor_bytes < 0:
            raise _invalid("ram_floor_bytes")
        if not isinstance(self.max_load_per_cpu, (int, float)) or isinstance(self.max_load_per_cpu, bool) or self.max_load_per_cpu <= 0:
            raise _invalid("max_load_per_cpu")
        if type(self.max_queued) is not int or self.max_queued < 1:
            raise _invalid("max_queued")
        if self.tick_seconds <= 0 or self.log_every_seconds <= 0:
            raise _invalid("tick_seconds")

    @property
    def total_slots(self) -> int:
        return self.small_max + self.roy_reserve


def percentile(samples: list[float] | deque[float], pct: float) -> float | None:
    """Перцентиль методом ближайшего ранга; пустая выборка — честное None, не выдуманный ноль."""
    if not samples:
        return None
    ordered = sorted(samples)
    rank = max(1, min(len(ordered), int(-(-pct * len(ordered) // 100))))
    return float(ordered[rank - 1])


@dataclass
class _Entry:
    seq: int
    kind: str
    work: Callable[[], Awaitable[Any]]
    future: asyncio.Future
    enqueued_at: float
    name: str


@dataclass
class _Running:
    entry: _Entry
    task: asyncio.Task
    started_at: float


@dataclass
class _Counters:
    rejected: int = 0
    admitted: int = 0
    finished: int = 0
    failed: int = 0
    waits_ms: deque[float] = field(default_factory=lambda: deque(maxlen=WAIT_SAMPLES))


class SmallAgentPool:
    """Пул малых агентов и резерв roy. Работа — фабрика корутины: тело не стартует до допуска."""

    def __init__(
        self,
        config: PoolConfig | None = None,
        *,
        probe: Callable[[], HostSample] = read_host_sample,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config if config is not None else PoolConfig()
        self._probe = probe
        self._clock = clock
        self._queue: deque[_Entry] = deque()
        self._running: dict[int, _Running] = {}
        self._counters = _Counters()
        self._seq = 0
        self._ticker: asyncio.Task | None = None
        self._closing = False
        self._last_sample: HostSample | None = None
        self._last_log = 0.0

    # ---- постановка ---------------------------------------------------------------------------------

    def submit(self, kind: str, work: Callable[[], Awaitable[Any]], *, name: str = "") -> asyncio.Future:
        """Поставить задачу в очередь. Переполнение очереди — `resource_wait` и счётчик rejected."""
        if kind not in KINDS:
            raise _invalid("kind")
        if self._closing:
            raise SwarmError(ErrorCode.resource_wait, retry_after_ms=_RETRY_AFTER_MS)
        if len(self._queue) >= self.config.max_queued:
            self._counters.rejected += 1
            log.warning("small-pool: очередь переполнена (%d), задача отклонена", len(self._queue))
            raise SwarmError(ErrorCode.resource_wait, retry_after_ms=_RETRY_AFTER_MS)
        self._seq += 1
        entry = _Entry(
            seq=self._seq,
            kind=kind,
            work=work,
            future=asyncio.get_running_loop().create_future(),
            enqueued_at=self._clock(),
            name=name or f"{kind}-{self._seq}",
        )
        self._queue.append(entry)
        self._pump()
        return entry.future

    # ---- допуск и порядок ---------------------------------------------------------------------------

    def _slot_available(self, kind: str) -> bool:
        if len(self._running) >= self.config.total_slots:
            return False
        if kind == "small":
            return sum(1 for r in self._running.values() if r.entry.kind == "small") < self.config.small_max
        return True

    def _admits(self, kind: str, sample: HostSample) -> bool:
        if sample.ram_available_bytes is None:
            return False
        estimate = self.config.small_ram_bytes if kind == "small" else self.config.roy_ram_bytes
        reserve = self.config.ram_floor_bytes
        if kind == "small":
            running_roy = sum(1 for r in self._running.values() if r.entry.kind == "roy")
            reserve += max(0, self.config.roy_reserve - running_roy) * self.config.roy_ram_bytes
            if sample.load1 is None or sample.load1 / max(1, sample.cpu_count) > self.config.max_load_per_cpu:
                return False
        return sample.ram_available_bytes - estimate >= reserve

    def _pump(self) -> None:
        """FIFO: слот берёт самая старая задача, которой он доступен и которую пускают ресурсы.
        Задачу, закрытую ресурсами, пропускаем: у roy другой допуск (без CPU-гейта), и малый
        не должен запирать резерв за собой; среди малых допуск одинаков, порядок не нарушается."""
        if self._closing or not self._queue:
            return
        sample = self._probe()
        self._last_sample = sample
        while self._queue:
            picked = None
            for entry in self._queue:
                if self._slot_available(entry.kind) and self._admits(entry.kind, sample):
                    picked = entry
                    break
            if picked is None:
                return
            self._queue.remove(picked)
            self._start(picked, sample)

    def _start(self, entry: _Entry, sample: HostSample) -> None:
        now = self._clock()
        self._counters.waits_ms.append((now - entry.enqueued_at) * 1000.0)
        self._counters.admitted += 1
        task = asyncio.get_running_loop().create_task(self._run(entry))
        self._running[entry.seq] = _Running(entry=entry, task=task, started_at=now)
        log.info(
            "small-pool: старт %s (kind=%s, wait=%.0fms, running=%d, queued=%d, ram_avail=%s)",
            entry.name, entry.kind, (now - entry.enqueued_at) * 1000.0,
            len(self._running), len(self._queue), sample.ram_available_bytes,
        )

    async def _run(self, entry: _Entry) -> None:
        try:
            result = await entry.work()
        except asyncio.CancelledError:
            if not entry.future.done():
                entry.future.cancel()
            raise
        except BaseException as exc:  # noqa: BLE001 — сбой задачи не роняет пул; итог получает вызывающий
            self._counters.failed += 1
            if not entry.future.done():
                entry.future.set_exception(exc)
        else:
            self._counters.finished += 1
            if not entry.future.done():
                entry.future.set_result(result)
        finally:
            self._running.pop(entry.seq, None)
            self._pump()

    # ---- жизненный цикл -----------------------------------------------------------------------------

    async def start(self) -> None:
        if self._ticker is None:
            self._last_log = self._clock()
            self._ticker = asyncio.get_running_loop().create_task(self._tick_loop())

    async def _tick_loop(self) -> None:
        while True:
            await asyncio.sleep(self.config.tick_seconds)
            try:
                self._pump()
                now = self._clock()
                if now - self._last_log >= self.config.log_every_seconds:
                    self._last_log = now
                    log.info("small-pool: %s", self.metrics())
            except Exception:  # noqa: BLE001 — тик не должен ронять службу
                log.exception("small-pool: сбой тика")

    async def aclose(self) -> None:
        self._closing = True
        if self._ticker is not None:
            self._ticker.cancel()
            await asyncio.gather(self._ticker, return_exceptions=True)
            self._ticker = None
        for entry in self._queue:
            if not entry.future.done():
                entry.future.cancel()
        self._queue.clear()
        tasks = [r.task for r in self._running.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._running.clear()

    # ---- метрики ------------------------------------------------------------------------------------

    def metrics(self) -> dict[str, Any]:
        """Снимок для /healthz и журнала; не бросает: сбой чтения /proc даёт None-поля."""
        try:
            sample = self._probe()
            self._last_sample = sample
        except Exception:  # noqa: BLE001 — метрики не имеют права ронять healthz
            sample = self._last_sample
        running_small = sum(1 for r in self._running.values() if r.entry.kind == "small")
        running_roy = len(self._running) - running_small
        waits = self._counters.waits_ms
        return {
            "small_max": self.config.small_max,
            "roy_reserve": self.config.roy_reserve,
            "running": len(self._running),
            "running_small": running_small,
            "running_roy": running_roy,
            "queued": len(self._queue),
            "rejected": self._counters.rejected,
            "admitted": self._counters.admitted,
            "finished": self._counters.finished,
            "failed": self._counters.failed,
            "wait_p50_ms": percentile(waits, 50),
            "wait_p95_ms": percentile(waits, 95),
            "ram_available_bytes": None if sample is None else sample.ram_available_bytes,
            "ram_total_bytes": None if sample is None else sample.ram_total_bytes,
            "process_rss_bytes": None if sample is None else sample.process_rss_bytes,
            "load1": None if sample is None else sample.load1,
            "cpu_count": None if sample is None else sample.cpu_count,
        }
