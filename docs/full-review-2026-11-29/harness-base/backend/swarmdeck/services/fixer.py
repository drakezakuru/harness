"""fixer — роль-лекарь: принимает stuck/сломанного агента и лечит, а не только сообщает.

Зачем отдельная роль (решение владельца 2026-10-17): overseer умеет только диагностировать
(«stuck», «looping»), roy-watch — механически перезапускать. Между ними нет никого, кто бы
поставил диагноз по существу и выбрал лечение. Fixer — этот слой.

Лесенка лечения (от дешёвого к дорогому), каждая ступень — с лимитом:
1. `continue`  — агент завис на длинном вызове: перезапуск с «продолжи с места» + отчёт о том,
                  на каком шаге остановился (берётся из хвоста лога).
2. `narrow`    — задача слишком большая (застрял на большом файле/прогоне): сузить задачу до
                  одного пункта и запустить заново с указанием, что уже сделано.
3. `remodel`   — модель не тянет (looping/бесконечные повторы): сменить модель по таблице
                  запасных (ПД-7, services/model_fallback) и перезапустить.
4. `handover`  — задача не для этой роли: передать Главному с диагнозом и рекомендацией
                  (другая роль/другая модель/нужен человек).
5. `escalate`  — все попытки исчерпаны: стоп + алерт владельцу через почтальона.

Границы: fixer НЕ правит код и не решает задачи; он управляет процессами и постановками.
Каждое действие — запись в журнал лечения (что за диагноз, что сделано, что помогло) —
это же уходит в librarian как «как лечили похожее».

Механика — без LLM для детекта (классификация из roy_watch/overseer); LLM нужен только на
формулировку сужённой задачи (этап narrow) и диагноза handover.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Порядок ступеней лечения: чем дальше, тем дороже вмешательство.
LADDER = ("continue", "narrow", "remodel", "handover", "escalate")

# Сколько раз можно применить каждую ступень к одному агенту за эпизод.
LIMITS = {"continue": 2, "narrow": 1, "remodel": 1, "handover": 1}

# Диагнозы (совпадают с вердиктами overseer, чтобы не переводить туда-обратно).
DIAGNOSES = ("stuck", "looping", "offtask", "needs_help", "violating", "broken", "dead")


@dataclass
class AgentState:
    """Наблюдаемые факты об агенте (собираются снаружи: roy-watch/overseer)."""

    name: str
    alive: bool
    log_age_sec: float
    files_changed: int
    log_tail: str = ""
    verdict: str | None = None  # вердикт overseer, если есть
    has_report: bool = False
    model: str = "kimi-k3"
    task_kind: str = ""  # например «сборка волны», «сид роли», «тесты»


@dataclass
class Episode:
    """История лечения одного агента за текущий эпизод (сбрасывается при выздоровлении)."""

    steps: dict[str, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def used(self, step: str) -> int:
        return int(self.steps.get(step, 0))

    def can(self, step: str) -> bool:
        return self.used(step) < LIMITS.get(step, 1)

    def take(self, step: str, note: str) -> None:
        self.steps[step] = self.used(step) + 1
        self.notes.append(f"{step}: {note}")

    def as_dict(self) -> dict[str, Any]:
        return {"steps": dict(self.steps), "notes": list(self.notes)}

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> Episode:
        if not isinstance(data, dict):
            return cls()
        steps = data.get("steps")
        notes = data.get("notes")
        return cls(
            steps={str(k): int(v) for k, v in steps.items()} if isinstance(steps, dict) else {},
            notes=[str(n) for n in notes] if isinstance(notes, list) else [],
        )


def diagnose(obs: AgentState, *, stale_sec: float = 600.0, loop_repeats: int = 3) -> str | None:
    """Диагноз по фактам. None — агент здоров или уже сдал работу.

    Правила (порядок важен):
    - REPORT.md есть → он сдал, лечить нечего (даже если процесс ещё жив);
    - процесса нет → dead;
    - вердикт overseer (stuck/looping/offtask/...) — доверяем ему, если он свежее фактов;
    - лог не растёт дольше stale_sec → stuck;
    - хвост лога — повторы одной строки → looping;
    - файлов ноль и лог старый → stuck.
    """
    if obs.has_report:
        return None
    if not obs.alive:
        return "dead"
    if obs.verdict in DIAGNOSES:
        return obs.verdict
    if obs.log_age_sec >= stale_sec:
        return "stuck"
    tail_lines = [ln.strip() for ln in obs.log_tail.strip().splitlines() if ln.strip()]
    if len(tail_lines) >= loop_repeats:
        last = tail_lines[-loop_repeats:]
        if len(set(last)) == 1:
            return "looping"
    return None


def next_step(diag: str, ep: Episode) -> str:
    """Какая ступень лечения следующая для этого диагноза и истории эпизода."""
    if diag in ("stuck", "dead"):
        for step in ("continue", "narrow", "remodel"):
            if ep.can(step):
                return step
        return "handover" if ep.can("handover") else "escalate"
    if diag == "looping":
        for step in ("remodel", "narrow", "continue"):
            if ep.can(step):
                return step
        return "handover" if ep.can("handover") else "escalate"
    if diag in ("offtask", "needs_help", "violating"):
        return "handover" if ep.can("handover") else "escalate"
    if diag == "broken":
        for step in ("continue", "remodel"):
            if ep.can(step):
                return step
        return "handover" if ep.can("handover") else "escalate"
    return "escalate"


def continue_prompt(obs: AgentState, last_report_step: str | None = None) -> str:
    """Приписка при перезапуске «продолжи с места»: где остановился и что уже сделано."""
    tail = " ".join(ln.strip() for ln in obs.log_tail.strip().splitlines()[-3:])[:400]
    parts = [
        "ПРОДОЛЖИ С МЕСТА. Ты уже работал над этой задачей и был перезапущен.",
        f"Последние шаги из твоего лога: {tail}" if tail else "Хвост лога пуст.",
    ]
    if last_report_step:
        parts.append(f"По твоему отчёту уже сделано: {last_report_step}")
    parts.append(
        "Не начинай заново: проверь, что уже есть в файлах (git status), и доведи недостающее. "
        "Если застрял на одном вызове — разбей его на части и продолжай."
    )
    return " ".join(parts)


def narrow_prompt(obs: AgentState, done_items: list[str] | None = None) -> str:
    """Сужение задачи: один пункт вместо всех, остальное — в отчёт как «не сделано»."""
    done = ", ".join(done_items) if done_items else "по логу ничего не завершено"
    return (
        "ЗАДАЧА СУЖЕНА. Ты застрял на объёме — теперь делай ТОЛЬКО первый незавершённый пункт.\n"
        f"Уже сделано: {done}.\n"
        "Порядок: выбери один пункт задания, доведи его до проверяемого результата "
        "(тест/файл/запуск), запиши в REPORT.md и заверши работу. Остальные пункты "
        "перечисли в отчёте как «не сделано: сужено fixer'ом». Не пытайся охватить всё."
    )


def handover_note(obs: AgentState, diag: str, ep: Episode) -> str:
    """Текст передачи Главному: диагноз, что пробовали, что рекомендуем."""
    tried = ", ".join(f"{k}×{v}" for k, v in ep.steps.items()) or "ничего"
    return (
        f"Передача Главному: агент {obs.name} (модель {obs.model}, задача: {obs.task_kind or 'не указана'}).\n"
        f"Диагноз: {diag}. Пробовали: {tried}.\n"
        f"Рекомендация: сменить роль/модель или разбить задачу; если задача требует решения "
        f"владельца — эскалировать ему."
    )


def escalate_note(obs: AgentState, diag: str, ep: Episode) -> str:
    tried = ", ".join(f"{k}×{v}" for k, v in ep.steps.items()) or "ничего"
    return (
        f"Fixer исчерпал попытки: {obs.name} — {diag}. Пробовали: {tried}. "
        f"Агент остановлен, нужен человек."
    )


def plan(obs: AgentState, ep: Episode, *, stale_sec: float = 600.0) -> dict[str, Any]:
    """Полный план лечения: диагноз → ступень → действие и текст.

    Возвращает {"diagnose": str|None, "step": str, "action": str, "text": str}.
    action: skip | restart | handover | stop.
    """
    diag = diagnose(obs, stale_sec=stale_sec)
    if diag is None:
        return {"diagnose": None, "step": "none", "action": "skip", "text": ""}
    step = next_step(diag, ep)
    if step == "continue":
        return {"diagnose": diag, "step": step, "action": "restart", "text": continue_prompt(obs)}
    if step == "narrow":
        return {"diagnose": diag, "step": step, "action": "restart", "text": narrow_prompt(obs)}
    if step == "remodel":
        return {"diagnose": diag, "step": step, "action": "restart", "text": "", "remodel": True}
    if step == "handover":
        return {"diagnose": diag, "step": step, "action": "handover", "text": handover_note(obs, diag, ep)}
    return {"diagnose": diag, "step": step, "action": "stop", "text": escalate_note(obs, diag, ep)}


# ------------------------------------------------------------------ состояние ----


def _state_path(root: str | Path) -> Path:
    return Path(root) / "fixer-state.json"


def load_episodes(root: str | Path) -> dict[str, Episode]:
    path = _state_path(root)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    agents = data.get("agents") if isinstance(data, dict) else None
    if not isinstance(agents, dict):
        return {}
    return {name: Episode.from_dict(ep) for name, ep in agents.items()}


def save_episodes(root: str | Path, episodes: dict[str, Episode]) -> None:
    path = _state_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"updated_at": int(time.time()), "agents": {k: v.as_dict() for k, v in episodes.items()}}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def apply(root: str | Path, obs: AgentState, *, stale_sec: float = 600.0) -> dict[str, Any]:
    """Применить план к состоянию эпизода и сохранить. Возвращает план + запись журнала."""
    episodes = load_episodes(root)
    ep = episodes.get(obs.name, Episode())
    result = plan(obs, ep, stale_sec=stale_sec)
    if result["action"] != "skip":
        ep.take(result["step"], result["diagnose"] or "")
        episodes[obs.name] = ep
        save_episodes(root, episodes)
    elif obs.name in episodes:
        episodes.pop(obs.name, None)  # выздоровел — эпизод закрыт
        save_episodes(root, episodes)
    return result
