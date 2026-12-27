"""Сторож застоя роя (`swarm_monitor`) и генератор UI-сводки `view.json` (`swarm_narrator`).

Порт трёхуровневой архитектуры Antigravity Swarm:
1. `SwarmMonitor`: детектор зависших воркеров по `state`, `last_read_seq`, `last_post_seq`
   и `last_activity_ts`, с авто-сигналом на разблокировку (`nudge` / `restart` / `escalate`)
   и анти-спам backoff.
2. `SwarmNarrator`: атомарная генерация `view.json` (< 64 KiB) для панели Overview в UI.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

VIEW_MAX_BYTES = 64 * 1024
_MENTION_RE = re.compile(r"@([a-z0-9][a-z0-9_-]{0,31})", re.IGNORECASE)


@dataclass
class MemberState:
    name: str
    role: str = "worker"  # coordinator | worker | narrator | monitor
    state: str = "waiting"  # waiting | paused | permission_ask | working | stopped | killed
    wake_mode: str = "mentions"  # mentions | anything | working
    last_read_seq: int = 0
    last_post_seq: int = 0
    last_nudged_seq: int = 0
    last_activity_ts: float = 0.0
    started_ts: float = 0.0
    timeout_s: float | None = None
    model: str = ""


_NON_HUNG_STATES = frozenset({"waiting", "paused", "permission_ask", "stopped", "killed"})


@dataclass(frozen=True)
class BoardPost:
    seq: int
    agent: str
    text: str
    timestamp: float = 0.0
    mentions: tuple[str, ...] = ()

    @classmethod
    def from_raw(cls, seq: int, agent: str, text: str, timestamp: float = 0.0) -> BoardPost:
        found = tuple(dict.fromkeys(m.lower() for m in _MENTION_RE.findall(text)))
        return cls(seq=seq, agent=agent, text=text, timestamp=timestamp, mentions=found)


@dataclass(frozen=True)
class StallAlert:
    kind: str  # unanswered_mention | unread_coordinator | worker_stuck | idle_stall
    target: str
    message: str
    seq_refs: tuple[int, ...]
    action: str  # nudge | restart | escalate
    fingerprint: str


class SwarmMonitor:
    """Детектор застоя роя с анти-спам backoff и эскалацией."""

    def __init__(
        self,
        *,
        stuck_threshold_s: float = 600.0,
        backoff_ticks: int = 3,
        max_alerts_per_stall: int = 3,
    ) -> None:
        self.stuck_threshold_s = stuck_threshold_s
        self.backoff_ticks = backoff_ticks
        self.max_alerts_per_stall = max_alerts_per_stall
        self._last_fingerprint: str = ""
        self._alerts_for_stall: int = 0
        self._ticks_since_alert: int = 0
        self._dormant_ticks: int = 0
        self._last_board_head: int = -1

    def evaluate(
        self,
        members: Sequence[MemberState],
        posts: Sequence[BoardPost],
        *,
        now_ts: float | None = None,
        head_seq: int | None = None,
        job_done: bool = False,
    ) -> StallAlert | None:
        ts = time.time() if now_ts is None else now_ts
        cur_head = max((p.seq for p in posts), default=0) if head_seq is None else head_seq
        live = [m for m in members if m.state != "killed" and m.role not in ("monitor", "narrator")]

        if job_done or not live:
            self._reset_stall()
            return None

        # 1. Разделение hung ≠ timeout:
        #    - waiting / paused / permission_ask НИКОГДА не помечаются hung.
        #    - Если задан timeout_s и он превышен от started_ts — worker_timeout.
        #    - Иначе если state == working и нет прогресса > stuck_threshold_s — worker_stuck (hung).
        for m in live:
            if m.state in _NON_HUNG_STATES:
                continue
            if (
                m.state == "working"
                and m.timeout_s is not None
                and m.timeout_s > 0
                and m.started_ts > 0
                and (ts - m.started_ts) > m.timeout_s
            ):
                fp = f"timeout:{m.name}:{int(m.started_ts)}"
                return self._emit_with_backoff(
                    StallAlert(
                        kind="worker_timeout",
                        target=m.name,
                        message=f"@coordinator [timeout] @{m.name} превысил таймаут {int(m.timeout_s)}с; рекомендуется отмена/перезапуск.",
                        seq_refs=(cur_head,) if cur_head > 0 else (),
                        action="restart",
                        fingerprint=fp,
                    ),
                    cur_head,
                )
            if m.state == "working" and m.last_activity_ts > 0 and (ts - m.last_activity_ts) > self.stuck_threshold_s:
                fp = f"stuck:{m.name}:{int(m.last_activity_ts)}"
                return self._emit_with_backoff(
                    StallAlert(
                        kind="worker_stuck",
                        target=m.name,
                        message=f"@coordinator [stall] @{m.name} в состоянии working без прогресса >{int(self.stuck_threshold_s)}с; рекомендуется перезапуск.",
                        seq_refs=(cur_head,) if cur_head > 0 else (),
                        action="restart",
                        fingerprint=fp,
                    ),
                    cur_head,
                )

        # Если кто-то активно работает в пределах порога — застоя нет.
        if any(m.state == "working" for m in live):
            self._reset_stall()
            self._last_board_head = cur_head
            return None

        # Все живые участники в waiting/stopped. Ищем первопричину.
        by_name = {m.name.lower(): m for m in live}

        # 2. Неотвеченное @mention на доске
        for post in reversed(posts):
            for target_name in post.mentions:
                member = by_name.get(target_name)
                if member is None or member.name == post.agent:
                    continue
                if post.seq > member.last_post_seq:
                    if member.last_nudged_seq >= post.seq:
                        fp = f"escalate:{member.name}:{post.seq}"
                        return self._emit_with_backoff(
                            StallAlert(
                                kind="unanswered_mention",
                                target="coordinator",
                                message=f"@coordinator [stall] @{member.name} не ответил на #{post.seq} после повторного пинга; возможно исчерпана квота/нужен перезапуск.",
                                seq_refs=(post.seq,),
                                action="escalate",
                                fingerprint=fp,
                            ),
                            cur_head,
                        )
                    fp = f"nudge:{member.name}:{post.seq}"
                    return self._emit_with_backoff(
                        StallAlert(
                            kind="unanswered_mention",
                            target=member.name,
                            message=f"@{member.name} [stall] сообщение #{post.seq} адресовано тебе, все остальные ждут.",
                            seq_refs=(post.seq,),
                            action="nudge",
                            fingerprint=fp,
                        ),
                        cur_head,
                    )

        # 3. Непрочитанные посты у координатора
        coord = next((m for m in live if m.role == "coordinator"), None)
        if coord is not None and cur_head > coord.last_read_seq:
            unread = tuple(p.seq for p in posts if p.seq > coord.last_read_seq)
            fp = f"unread_coord:{coord.last_read_seq}:{cur_head}"
            return self._emit_with_backoff(
                StallAlert(
                    kind="unread_coordinator",
                    target=coord.name,
                    message=f"@{coord.name} [stall] непрочитанные сообщения #{coord.last_read_seq + 1}..#{cur_head}; все воркеры ждут.",
                    seq_refs=unread or (cur_head,),
                    action="nudge",
                    fingerprint=fp,
                ),
                cur_head,
            )

        # 4. Общий простой роя
        fp = f"idle:{cur_head}:{','.join(sorted(f'{m.name}:{m.state}' for m in live))}"
        return self._emit_with_backoff(
            StallAlert(
                kind="idle_stall",
                target=coord.name if coord else live[0].name,
                message=f"@coordinator [stall] все участники ({len(live)}) в ожидании на #{cur_head}.",
                seq_refs=(cur_head,) if cur_head > 0 else (),
                action="nudge",
                fingerprint=fp,
            ),
            cur_head,
        )

    def _reset_stall(self) -> None:
        self._last_fingerprint = ""
        self._alerts_for_stall = 0
        self._ticks_since_alert = 0

    def _emit_with_backoff(self, alert: StallAlert, cur_head: int) -> StallAlert | None:
        board_changed = cur_head != self._last_board_head
        self._last_board_head = cur_head
        if alert.fingerprint != self._last_fingerprint:
            self._last_fingerprint = alert.fingerprint
            self._alerts_for_stall = 1
            self._ticks_since_alert = 0
            return alert

        self._ticks_since_alert += 1
        if self._alerts_for_stall >= self.max_alerts_per_stall:
            return None
        if board_changed or self._ticks_since_alert >= self.backoff_ticks:
            self._alerts_for_stall += 1
            self._ticks_since_alert = 0
            return alert
        return None


class SwarmNarrator:
    """Генератор структурированной сводки `view.json` для панели Swarm Overview."""

    @staticmethod
    def build_view(
        *,
        headline: str,
        members: Sequence[MemberState],
        posts: Sequence[BoardPost],
        as_of_seq: int | None = None,
        goal_title: str = "",
        phase_label: str = "Execution",
        phase_index: int = 1,
        phase_total: int = 1,
        workstreams: list[dict[str, Any]] | None = None,
        attention: list[dict[str, Any]] | None = None,
        milestones: list[dict[str, Any]] | None = None,
        risks: list[dict[str, Any]] | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now_ts is None else now_ts
        seq = max((p.seq for p in posts), default=0) if as_of_seq is None else as_of_seq
        updated_at = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        working = [m.name for m in members if m.state == "working"]
        waiting = [m.name for m in members if m.state == "waiting"]
        running_summary = (
            f"Работают: {', '.join(working)}" if working
            else f"Все в ожидании ({len(waiting)} уч.) на #{seq}"
        )[:200]

        now_map = {m.name: m.state[:48] for m in members}
        return {
            "version": 1,
            "as_of_seq": seq,
            "updated_at": updated_at,
            "headline": headline[:300],
            "running_summary": running_summary,
            "goal": {
                "title": (goal_title or headline)[:80],
                "line": running_summary[:120],
            },
            "phase": {
                "label": phase_label[:40],
                "index": max(1, phase_index),
                "total": max(1, phase_total),
            },
            "workstreams": list(workstreams or [])[:40],
            "attention": list(attention or [])[:30],
            "milestones": list(milestones or [])[:30],
            "risks": list(risks or [])[:30],
            "now": now_map,
        }

    @staticmethod
    def write_view_atomic(path: Path | str, view: dict[str, Any]) -> Path:
        dest = Path(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(view, ensure_ascii=False, indent=2) + "\n"
        encoded = payload.encode("utf-8")
        if len(encoded) > VIEW_MAX_BYTES:
            raise ValueError(f"view.json превысил лимит {VIEW_MAX_BYTES} байт ({len(encoded)} байт)")
        if dest.is_symlink():
            raise ValueError(f"view.json не может быть symlink: {dest}")
        tmp_name = f".{dest.name}.tmp.{os.getpid()}.{time.time_ns()}"
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        write_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        dir_fd = os.open(str(dest.parent), dir_flags)
        try:
            fd = os.open(tmp_name, write_flags, 0o600, dir_fd=dir_fd)
            try:
                os.fchmod(fd, 0o600)
                view_buf = memoryview(encoded)
                written = 0
                while written < len(view_buf):
                    written += os.write(fd, view_buf[written:])
                os.fsync(fd)
            except BaseException:
                os.close(fd)
                try:
                    os.unlink(tmp_name, dir_fd=dir_fd)
                except OSError:
                    pass
                raise
            else:
                os.close(fd)
            os.replace(tmp_name, dest.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        return dest


@dataclass(frozen=True)
class ChurnAlert:
    """Алерт о повторной переработке одного и того же файла (A20: шаги и секунды, без токенов)."""

    kind: str  # file_churn
    path: str
    count: int
    threshold: int
    workers: tuple[str, ...]
    action: str  # pause_and_review
    message: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "path": self.path,
            "count": self.count,
            "threshold": self.threshold,
            "workers": list(self.workers),
            "action": self.action,
            "message": self.message,
        }


@dataclass
class _ChurnEvent:
    ts: float
    worker: str
    step: int | None


class ChurnTracker:
    """Детектор churn (бесконечных переделок одного файла) для координатора роя.

    A20: лимиты задаются только количеством правок (шагов) и временным окном (`window_s`).
    """

    def __init__(
        self,
        *,
        threshold: int = 3,
        window_s: float = 1800.0,
        cooldown_edits: int = 2,
    ) -> None:
        if threshold < 2:
            raise ValueError("threshold must be >= 2")
        if window_s <= 0:
            raise ValueError("window_s must be > 0")
        if cooldown_edits < 1:
            raise ValueError("cooldown_edits must be >= 1")
        self.threshold = threshold
        self.window_s = window_s
        self.cooldown_edits = cooldown_edits
        self._events: dict[str, list[_ChurnEvent]] = {}
        self._last_alert_count: dict[str, int] = {}

    @staticmethod
    def _norm_path(path: str) -> str:
        raw = str(path or "").strip().replace("\\", "/")
        while raw.startswith("./"):
            raw = raw[2:]
        return raw

    def _prune(self, norm: str, now_ts: float) -> list[_ChurnEvent]:
        cutoff = now_ts - self.window_s
        kept = [ev for ev in self._events.get(norm, ()) if ev.ts >= cutoff]
        if kept:
            self._events[norm] = kept
        else:
            self._events.pop(norm, None)
            self._last_alert_count.pop(norm, None)
        return kept

    def record_edit(
        self,
        path: str,
        *,
        worker: str = "",
        step: int | None = None,
        now_ts: float | None = None,
    ) -> ChurnAlert | None:
        """Зафиксировать правку файла и вернуть `ChurnAlert` при достижении порога."""
        norm = self._norm_path(path)
        if not norm:
            return None
        ts = time.time() if now_ts is None else float(now_ts)
        events = self._prune(norm, ts)
        events.append(_ChurnEvent(ts=ts, worker=str(worker or "").strip(), step=step))
        self._events[norm] = events
        count = len(events)
        if count < self.threshold:
            return None
        last = self._last_alert_count.get(norm)
        if last is not None and (count - last) < self.cooldown_edits:
            return None
        self._last_alert_count[norm] = count
        workers = tuple(dict.fromkeys(ev.worker for ev in events if ev.worker))
        who = f" ({', '.join(workers)})" if workers else ""
        return ChurnAlert(
            kind="file_churn",
            path=norm,
            count=count,
            threshold=self.threshold,
            workers=workers,
            action="pause_and_review",
            message=(
                f"@coordinator [churn] {norm} переписан {count} раз за {int(self.window_s)}с{who}; "
                "остановитесь и проверьте спеку/границы перед следующей правкой."
            ),
        )

    def hot_paths(self, *, now_ts: float | None = None) -> list[dict[str, Any]]:
        """Вернуть файлы, достигшие или превысившие порог churn в текущем окне."""
        ts = time.time() if now_ts is None else float(now_ts)
        out: list[dict[str, Any]] = []
        for norm in sorted(list(self._events)):
            events = self._prune(norm, ts)
            if len(events) >= self.threshold:
                out.append(
                    {
                        "path": norm,
                        "count": len(events),
                        "workers": list(dict.fromkeys(ev.worker for ev in events if ev.worker)),
                    }
                )
        out.sort(key=lambda item: (-item["count"], item["path"]))
        return out

    def reset(self, path: str | None = None) -> None:
        if path is None:
            self._events.clear()
            self._last_alert_count.clear()
            return
        norm = self._norm_path(path)
        self._events.pop(norm, None)
        self._last_alert_count.pop(norm, None)
