"""Uptime-сторож (Тир 4, `архитектура/РОЛИ-2026-10-17.md`): латентность и деградация поверх опроса служб.

Существующий `service_registry.probe_all` отвечает «жив/мёртв» по одному запросу к `/health` и меряет
латентность одиночной пробы. Этот модуль — сторож с памятью: скользящее окно последних проб на службу,
настраиваемые пороги латентности (медленный ответ = пред-падение), счётчик флапов и снимок
статус-страницы для панели. Снимок — JSON-файл, который отдаёт роут `/api/uptime`; периодический запуск
привязывается к планировщику отдельно (точка подключения — в отчёте агента U).
"""

from __future__ import annotations

import json
import math
import os
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from swarmdeck.services import service_registry
from swarmdeck.wire.types import format_time

LatencyClass = Literal["ok", "slow", "crit"]
ServiceState = Literal["ok", "degraded", "down"]

SCHEMA_VERSION = "0.1"


@dataclass(frozen=True)
class UptimeThresholds:
    """Пороги сторожа. Константы проекта; меняются правкой здесь или подачей другого экземпляра.

    warn_ms: ответ медленнее — проба «slow»; сама по себе не деградация, но копится в окне.
    crit_ms: ответ медленнее — «crit»: одиночный ответ уже пред-падение (служба «degraded»).
    window: сколько последних проб хранится на службу (и участвует в статистике).
    min_samples: меньше проб в окне — выводов по окну нет (честное «мало данных», без деградации по доле).
    slow_fraction: доля slow+crit в окне, начиная с которой фиксируется устойчивая деградация.
    stale_seconds: снимок статус-файла старше — статус-страница помечает его протухшим.
    """

    warn_ms: int = 800
    crit_ms: int = 2500
    window: int = 20
    min_samples: int = 5
    slow_fraction: float = 0.5
    stale_seconds: int = 300

    def __post_init__(self) -> None:
        if not 0 < self.warn_ms < self.crit_ms:
            raise ValueError("пороги латентности: нужно 0 < warn_ms < crit_ms")
        if self.window < 1 or not 1 <= self.min_samples <= self.window:
            raise ValueError("окно: нужно window >= 1 и 1 <= min_samples <= window")
        if not 0 < self.slow_fraction <= 1 or not math.isfinite(self.slow_fraction):
            raise ValueError("slow_fraction: нужно 0 < slow_fraction <= 1")
        if self.stale_seconds < 1:
            raise ValueError("stale_seconds: нужно >= 1")


DEFAULT_THRESHOLDS = UptimeThresholds()


def classify_latency(latency_ms: int | None, thresholds: UptimeThresholds = DEFAULT_THRESHOLDS) -> LatencyClass:
    """Класс латентности одной пробы; без измерения (down) класса нет — это не «медленно», это «нет ответа»."""
    if latency_ms is None:
        return "ok"
    if latency_ms >= thresholds.crit_ms:
        return "crit"
    if latency_ms >= thresholds.warn_ms:
        return "slow"
    return "ok"


def percentile(sorted_values: Sequence[int], q: float) -> float | None:
    """Перцентиль по ближайшему рангу; пустой ряд честно даёт None."""
    if not sorted_values:
        return None
    rank = math.ceil(q / 100 * len(sorted_values))
    return float(sorted_values[min(max(rank, 1), len(sorted_values)) - 1])


@dataclass(frozen=True)
class Sample:
    """Одна проба службы: момент (epoch, UTC), исход опроса и латентность."""

    at: float
    state: str  # как у service_registry: ok / degraded / down
    latency_ms: int | None

    def to_dict(self) -> dict[str, Any]:
        return {"at": self.at, "state": self.state, "latency_ms": self.latency_ms}

    @staticmethod
    def from_dict(raw: Any) -> Sample | None:
        """Разбор сохранённой пробы; битая запись отбрасывается (возврат None), а не роняет загрузку."""
        if not isinstance(raw, dict):
            return None
        at, state, latency = raw.get("at"), raw.get("state"), raw.get("latency_ms")
        if not isinstance(at, int | float) or not math.isfinite(at) or state not in ("ok", "degraded", "down"):
            return None
        if latency is not None and (not isinstance(latency, int | float) or isinstance(latency, bool) or latency < 0):
            return None
        return Sample(at=float(at), state=state, latency_ms=None if latency is None else int(latency))


@dataclass
class _ServiceHistory:
    title: str = ""
    samples: deque[Sample] = field(default_factory=deque)
    flaps: int = 0  # смены классифицированного состояния (ok/degraded/down) за время жизни сторожа
    last_classified: ServiceState | None = None


class UptimeWatch:
    """Память сторожа: окно проб на службу и вывод состояния с причинами."""

    def __init__(
        self,
        thresholds: UptimeThresholds = DEFAULT_THRESHOLDS,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.thresholds = thresholds
        self._clock = clock
        self._services: dict[str, _ServiceHistory] = {}

    def observe(self, name: str, title: str, *, state: str, latency_ms: int | None) -> dict[str, Any]:
        """Записывает пробу одной службы и возвращает её текущий вид (см. `evaluate`)."""
        if state not in ("ok", "degraded", "down"):
            raise ValueError("state: ok / degraded / down")
        if latency_ms is not None and latency_ms < 0:
            raise ValueError("latency_ms: >= 0 или None")
        history = self._services.setdefault(
            name, _ServiceHistory(samples=deque(maxlen=self.thresholds.window))
        )
        history.title = title or history.title
        history.samples.append(Sample(at=self._clock(), state=state, latency_ms=latency_ms))
        classified = self._classify(history)
        if history.last_classified is not None and classified != history.last_classified:
            history.flaps += 1
        history.last_classified = classified
        return self.evaluate(name)

    def observe_probe(self, probe: Mapping[str, Any]) -> dict[str, Any]:
        """Принимает результат `service_registry.probe` как есть (name/title/state/latency_ms)."""
        latency = probe.get("latency_ms")
        return self.observe(
            str(probe.get("name") or ""),
            str(probe.get("title") or ""),
            state=str(probe.get("state") or "down"),
            latency_ms=latency if isinstance(latency, int) else None,
        )

    def _classify(self, history: _ServiceHistory) -> ServiceState:
        return str(self._view(history)["state"])  # классификация = состояние вида

    def _view(self, history: _ServiceHistory) -> dict[str, Any]:
        th = self.thresholds
        samples = list(history.samples)
        latest = samples[-1] if samples else None
        reasons: list[str] = []
        state: ServiceState = "ok"
        if latest is not None:
            if latest.state == "down":
                state, reasons = "down", ["unreachable"]
            else:
                if latest.state == "degraded":
                    reasons.append("health")  # тело /health само сообщило нездоровье
                latest_class = classify_latency(latest.latency_ms, th)
                if latest_class == "crit":
                    reasons.append("latency_crit")  # одиночный crit — уже пред-падение
                slow = sum(
                    1 for s in samples if classify_latency(s.latency_ms, th) in ("slow", "crit")
                )
                if len(samples) >= th.min_samples and slow / len(samples) >= th.slow_fraction:
                    reasons.append("latency_sustained")  # устойчивая деградация по окну
                if reasons and state != "down":
                    state = "degraded"
        latencies = sorted(s.latency_ms for s in samples if s.latency_ms is not None)
        up = sum(1 for s in samples if s.state != "down")
        return {
            "state": state,
            "reasons": reasons,
            "samples": len(samples),
            "uptime_ratio": (up / len(samples)) if samples else None,
            "flaps": history.flaps,
            "latency": {
                "last_ms": latest.latency_ms if latest else None,
                "avg_ms": (round(sum(latencies) / len(latencies), 1)) if latencies else None,
                "p95_ms": percentile(latencies, 95),
                "max_ms": latencies[-1] if latencies else None,
            },
        }

    def evaluate(self, name: str) -> dict[str, Any]:
        """Текущий вид одной службы; неизвестное имя — честный пустой вид без выдуманного состояния."""
        history = self._services.get(name)
        if history is None or not history.samples:
            return {
                "name": name,
                "title": history.title if history else "",
                "state": None,
                "reasons": [],
                "samples": 0,
                "uptime_ratio": None,
                "flaps": 0,
                "latency": {"last_ms": None, "avg_ms": None, "p95_ms": None, "max_ms": None},
            }
        return {"name": name, "title": history.title, **self._view(history)}

    def snapshot(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Снимок статус-страницы: все службы + общий итог (худшее состояние выигрывает)."""
        moment = now or datetime.now(UTC)
        services = [self.evaluate(name) for name in sorted(self._services)]
        states = [s["state"] for s in services if s["state"] is not None]
        if not states:
            overall: str | None = "no_data"
        elif "down" in states:
            overall = "down"
        elif "degraded" in states:
            overall = "degraded"
        else:
            overall = "ok"
        th = self.thresholds
        return {
            "schema_version": SCHEMA_VERSION,
            "generated_at": format_time(moment),
            "thresholds": {
                "warn_ms": th.warn_ms,
                "crit_ms": th.crit_ms,
                "window": th.window,
                "min_samples": th.min_samples,
                "slow_fraction": th.slow_fraction,
            },
            "overall": overall,
            "services": services,
        }

    def save(self, path: str | Path) -> None:
        """Сохраняет историю атомарно (tmp + replace): читатель никогда не видит половину файла."""
        payload = {
            "schema_version": SCHEMA_VERSION,
            "services": {
                name: {
                    "title": h.title,
                    "flaps": h.flaps,
                    "last_classified": h.last_classified,
                    "samples": [s.to_dict() for s in h.samples],
                }
                for name, h in sorted(self._services.items())
            },
        }
        _atomic_write_json(path, payload)

    @staticmethod
    def load(
        path: str | Path,
        thresholds: UptimeThresholds = DEFAULT_THRESHOLDS,
        *,
        clock: Callable[[], float] = time.time,
    ) -> UptimeWatch:
        """Поднимает историю из файла; битый/отсутствующий файл — пустой сторож, а не падение."""
        watch = UptimeWatch(thresholds, clock=clock)
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return watch
        services = payload.get("services") if isinstance(payload, dict) else None
        if not isinstance(services, dict):
            return watch
        for name, raw in services.items():
            if not isinstance(name, str) or not isinstance(raw, dict):
                continue
            history = _ServiceHistory(
                title=str(raw.get("title") or ""),
                samples=deque(maxlen=thresholds.window),
                flaps=raw.get("flaps") if isinstance(raw.get("flaps"), int) else 0,
                last_classified=raw.get("last_classified")
                if raw.get("last_classified") in ("ok", "degraded", "down")
                else None,
            )
            for raw_sample in raw.get("samples") if isinstance(raw.get("samples"), list) else []:
                sample = Sample.from_dict(raw_sample)
                if sample is not None:
                    history.samples.append(sample)
            if history.samples:
                watch._services[name] = history
        return watch


async def probe_round(
    entries: Sequence[service_registry.ServiceEntry],
    watch: UptimeWatch,
    *,
    limit_seconds: float = 2.0,
) -> dict[str, Any]:
    """Один круг сторожа: опрос всех служб из реестра, запись в историю, снимок статус-страницы."""
    probes = await service_registry.probe_all(list(entries), limit_seconds=limit_seconds)
    for probe in probes:
        watch.observe_probe(probe)
    return watch.snapshot()


def _atomic_write_json(path: str | Path, payload: Mapping[str, Any]) -> None:
    target = Path(path)
    tmp = target.with_name(target.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.replace(tmp, target)


def write_status(path: str | Path, snapshot: Mapping[str, Any]) -> None:
    """Пишет снимок статус-страницы атомарно; в файл попадает только публичный вид (без адресов)."""
    _atomic_write_json(path, snapshot)


def read_status(
    path: str | Path,
    *,
    stale_after: int = DEFAULT_THRESHOLDS.stale_seconds,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Читает снимок для статус-страницы; отсутствующий/битый файл — None (роут скажет «нет данных»).

    Возвращает (словарём) снимок с полями `stale`/`age_seconds`: протухший снимок показывается,
    но честно помечается, чтобы панель не выдавала старое за живое.
    """
    try:
        raw = Path(path).read_text(encoding="utf-8")
        payload = json.loads(raw)
        mtime = Path(path).stat().st_mtime
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
        return None
    moment = now or datetime.now(UTC)
    age = max(0.0, moment.timestamp() - mtime)
    return {**payload, "stale": age > stale_after, "age_seconds": int(age)}
