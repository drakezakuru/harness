"""idealswarm B1: Главный (conductor) — чат, план роя с ценником, сухой прогон, запуск, шаблоны, сводка.

Главный сам задач не исполняет: он ведёт диалог и предлагает план. Запуск плана создаёт одну корневую задачу
`recruiter` (она раздаёт детей в пределах лимитов дерева). Модель подставляется снаружи (`ChatFn`).
"""

from __future__ import annotations

import json
import os
import re
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.core import Task
from swarmdeck.core.models.journal import SessionRun
from swarmdeck.core.models.royal import ChatMessage, ChatSession, PlanTemplate, SwarmPlan
from swarmdeck.core.models.usage import UsageEventRow, UsageSettlement
from swarmdeck.roy_control import queue as roy_queue
from swarmdeck.services import chat_compaction, chat_history, tasks
from swarmdeck.wire.chat_history import DEFAULT_PAGE_SIZE
from swarmdeck.wire.enums import TERMINAL_TASK_STATES, TaskState
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

ChatFn = Callable[[list[dict[str, str]]], Awaitable[str]]

MAX_AGENTS = tasks.MAX_TASKS_PER_TREE  # решение владельца: 50 агентов на дерево
MAX_PLAN_ENTRIES = tasks.MAX_CHILDREN_PER_TASK
MAX_COUNT_PER_ENTRY = 10
# Волна 4 (МАСТЕР-РОЙ): план чата — не «агенты ×count», а шаги с зоной, требованием ресурсов,
# моделью и лимитом бюджета. Лимит шагов — тот же потолок дерева.
MAX_PLAN_STEPS = tasks.MAX_TASKS_PER_TREE
MAX_STEP_BUDGET_USD = 100.0
DEFAULT_STEP_BUDGET_USD = 1.0
ZONES = ("swarmdeck", "site", "game")
REQUIRE_KEYS = ("cpu", "ram_mb", "disk_gb")
PLAN_ROLES = (
    "researcher", "finder", "browser", "coder", "designer",
    "scout", "reviewer", "coder-clean",
    "translator", "editor", "channel-analyst", "contenter", "documentalist",
    "gd-writer", "gd-sound", "gd-balancer", "key-validator",
    "finding-researcher", "finding-claimer", "finding-auditor",
    # судья и аудитор решений — служебные роли, но и им бывает задача от владельца (разобрать спорный вердикт)
    "action-judge", "decision-auditor",
)
HISTORY_LIMIT = 30
# грубые оценки на одного агента: (USD, минуты); ценник — ориентир, а не обещание
ROLE_ESTIMATE = {
    "researcher": (0.05, 6), "finder": (0.04, 5), "browser": (0.12, 12), "coder": (0.15, 15), "designer": (0.10, 15),
    "scout": (0.04, 5), "reviewer": (0.04, 4), "coder-clean": (0.15, 15),
    "translator": (0.05, 6), "editor": (0.05, 6), "channel-analyst": (0.05, 6), "contenter": (0.08, 10),
    "documentalist": (0.05, 8), "gd-writer": (0.08, 10), "gd-sound": (0.06, 8), "gd-balancer": (0.06, 8),
    "key-validator": (0.04, 5),
    "finding-researcher": (0.08, 10), "finding-claimer": (0.15, 18), "finding-auditor": (0.06, 8),
    "action-judge": (0.03, 4), "decision-auditor": (0.05, 8),
}
ROLE_TOKEN_ESTIMATE = {
    "researcher": (45_000, 12), "finder": (35_000, 10), "browser": (80_000, 22), "coder": (110_000, 28),
    "recruiter": (25_000, 6), "designer": (60_000, 15),
    "scout": (35_000, 10), "reviewer": (30_000, 8), "coder-clean": (110_000, 28),
    "translator": (40_000, 10), "editor": (40_000, 10), "channel-analyst": (40_000, 10), "contenter": (60_000, 14),
    "documentalist": (45_000, 12), "gd-writer": (60_000, 14), "gd-sound": (45_000, 10), "gd-balancer": (45_000, 10),
    "key-validator": (30_000, 8),
    "finding-researcher": (60_000, 14), "finding-claimer": (110_000, 26), "finding-auditor": (45_000, 10),
    "action-judge": (20_000, 6), "decision-auditor": (45_000, 12),
}
CALIBRATION_MIN_TASKS = 2

SYSTEM_PROMPT = f"""Ты — Главный агент роя swarmdeck. Рой ищет информацию в интернете, работает в браузере, пишет код, проектирует макеты
панели и находит бесплатные тарифы, промо-кредиты и API-ключи сервисов. Ты не исполняешь задачи, а превращаешь идею владельца в план роя.
Карта «домен → роль»:
- тема, вопрос, сравнение, анализ с первоисточниками → researcher;
- халява, офферы, промо-кредиты, условия и сроки сервисов → finder;
- страница с JS, входом, капчей, действия на сайте → browser;
- код, тесты, патчи в репозитории → coder (незаякоренная задача, где чужой контекст мешает, → coder-clean);
- макет, экран, вёрстка панели → designer;
- разведка целей для claim → scout; проверка чужого отчёта → reviewer;
- перевод → translator; редактура текста → editor; статистика канала → channel-analyst; черновик поста → contenter;
- актуальность документации репозитория → documentalist;
- текст/диалоги игры → gd-writer; звук/музыка игры → gd-sound; баланс чисел игры → gd-balancer;
- проверка, жив ли ключ/токен → key-validator; разбор спорного решения агента → decision-auditor.
Примеры маршрутизации: «выясни условия оффера X» → finder; «открой страницу с входом и пройди форму» → browser; «нарисуй экран „Рой“
для панели» → designer. В план ставь только роли из перечня схемы JSON — остальные роли запускают планировщик и сервисы, не план.
Отвечай ТОЛЬКО одним JSON-объектом: {{"reply": "<текст владельцу>", "plan": null | {{"title": "...", "goal": "...",
"steps": [{{"zone": "<{'|'.join(ZONES)}>", "prompt": "<задание агенту>", "requires": {{"ram_mb": 512}},
"role": "<{'|'.join(PLAN_ROLES)}>", "model": "<имя модели или null>", "budget": 1.0,
"depends_on": []}}]}}}}.
`zone` — какой код правится: swarmdeck (этот проект), site (сайт), game (игра). `requires` — оценка ресурсов шага
(cpu — millicores, ram_mb — мегабайты, disk_gb — гигабайты; можно опустить). `budget` — предел расхода шага в USD.
`depends_on` — номера шагов (с 1), которые должны завершиться `done` раньше этого шага; циклы и ссылки на
несуществующие шаги запрещены. Пустой список — шаг можно запускать сразу.
Если идею можно понять разумно — сразу верни план и в reply коротко назови допущения. Уточняющий вопрос (ровно один, plan: null) —
только когда без ответа план бесполезен; критичный вопрос (ключи, деньги, прод, удаление, доступы) будет отправлен владельцу.
План: не больше {MAX_PLAN_STEPS} шагов, бюджет шага от 0 до {MAX_STEP_BUDGET_USD:g} USD. Не проси и не повторяй секреты."""


def _invalid(field: str, code: str = "invalid") -> SwarmError:
    return SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field=field, code=code)])


def validate_plan(raw: Any) -> dict[str, Any]:
    """Нормализует план и отвергает всё вне лимитов; возвращает чистую копию."""
    if not isinstance(raw, dict):
        raise _invalid("plan")
    title, goal, agents = raw.get("title"), raw.get("goal"), raw.get("agents")
    if not isinstance(title, str) or not title.strip() or len(title) > 200:
        raise _invalid("plan.title")
    if not isinstance(goal, str) or not goal.strip() or len(goal) > 8000:
        raise _invalid("plan.goal")
    if not isinstance(agents, list) or not 1 <= len(agents) <= MAX_PLAN_ENTRIES:
        raise _invalid("plan.agents")
    clean: list[dict[str, Any]] = []
    total = 0
    for i, item in enumerate(agents):
        if not isinstance(item, dict):
            raise _invalid(f"plan.agents.{i}")
        role, agent_goal, count = item.get("role"), item.get("goal"), item.get("count", 1)
        if role not in PLAN_ROLES:
            raise _invalid(f"plan.agents.{i}.role")
        if not isinstance(agent_goal, str) or not agent_goal.strip() or len(agent_goal) > 4000:
            raise _invalid(f"plan.agents.{i}.goal")
        if type(count) is not int or not 1 <= count <= MAX_COUNT_PER_ENTRY:
            raise _invalid(f"plan.agents.{i}.count")
        total += count
        clean.append({"role": role, "goal": agent_goal.strip(), "count": count})
    if total > MAX_AGENTS - 1:  # один слот занимает корневой рекрутер
        raise _invalid("plan.agents", "too_many_agents")
    return {"title": title.strip(), "goal": goal.strip(), "agents": clean}


_MODEL_RE = re.compile(r"^[A-Za-z0-9._:/@-]{1,120}$")


def _valid_requires(raw: Any, field: str) -> dict[str, int | float]:
    """Требования шага: только известные ключи и неотрицательные числа (bool — не число)."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise _invalid(field)
    clean: dict[str, int | float] = {}
    for key, value in raw.items():
        if key not in REQUIRE_KEYS or isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
            raise _invalid(f"{field}.{key}")
        clean[key] = value
    return clean


def _valid_depends_on(raw: Any, *, field: str, step_no: int, step_count: int) -> list[int]:
    """Зависимости шага: номера шагов (1..N), без bool, дублей и ссылки на себя."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise _invalid(field)
    clean: list[int] = []
    for value in raw:
        if type(value) is not int or not 1 <= value <= step_count:
            raise _invalid(field)
        if value == step_no:
            raise _invalid(field, "cycle")
        if value not in clean:
            clean.append(value)
    return sorted(clean)


def _has_cycle(edges: list[list[int]]) -> bool:
    """Kahn: `edges[i]` — номера шагов, от которых зависит шаг i+1 (рёбра dep → i+1)."""
    count = len(edges)
    indegree = [0] * count
    outgoing: list[list[int]] = [[] for _ in range(count)]
    for target, sources in enumerate(edges):
        indegree[target] = len(sources)
        for source in sources:
            outgoing[source - 1].append(target)
    queue = [i for i, degree in enumerate(indegree) if degree == 0]
    visited = 0
    while queue:
        node = queue.pop()
        visited += 1
        for nxt in outgoing[node]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    return visited != count


def validate_roy_plan(raw: Any) -> dict[str, Any]:
    """План Волны 4: шаги `{zone, prompt, requires, role, model, budget, depends_on}`.

    Старая схема `agents` продолжает приниматься (история и шаблоны), но новый планировщик
    возвращает именно шаги: у каждого свой исполнитель, модель и лимит расхода.
    `depends_on` — номера шагов (с 1), которые должны быть `done` до запуска этого шага;
    старые планы без поля считаются независимыми (`depends_on: []`).
    """
    if not isinstance(raw, dict):
        raise _invalid("plan")
    title, goal, steps = raw.get("title"), raw.get("goal"), raw.get("steps")
    if not isinstance(title, str) or not title.strip() or len(title) > 200:
        raise _invalid("plan.title")
    if not isinstance(goal, str) or not goal.strip() or len(goal) > 8000:
        raise _invalid("plan.goal")
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_PLAN_STEPS:
        raise _invalid("plan.steps")
    step_count = len(steps)
    clean: list[dict[str, Any]] = []
    edges: list[list[int]] = []
    for i, item in enumerate(steps):
        if not isinstance(item, dict):
            raise _invalid(f"plan.steps.{i}")
        zone, prompt, role = item.get("zone"), item.get("prompt"), item.get("role")
        if zone not in ZONES:
            raise _invalid(f"plan.steps.{i}.zone")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 8000:
            raise _invalid(f"plan.steps.{i}.prompt")
        if role not in PLAN_ROLES:
            raise _invalid(f"plan.steps.{i}.role")
        model = item.get("model")
        if model is not None and (not isinstance(model, str) or _MODEL_RE.fullmatch(model) is None):
            raise _invalid(f"plan.steps.{i}.model")
        budget = item.get("budget", DEFAULT_STEP_BUDGET_USD)
        if isinstance(budget, bool) or not isinstance(budget, int | float) or not 0 <= budget <= MAX_STEP_BUDGET_USD:
            raise _invalid(f"plan.steps.{i}.budget")
        depends_on = _valid_depends_on(
            item.get("depends_on"), field=f"plan.steps.{i}.depends_on", step_no=i + 1, step_count=step_count
        )
        edges.append(depends_on)
        clean.append({
            "zone": zone,
            "prompt": prompt.strip(),
            "requires": _valid_requires(item.get("requires"), f"plan.steps.{i}.requires"),
            "role": role,
            "model": model,
            "budget": round(float(budget), 4),
            "depends_on": depends_on,
        })
    if _has_cycle(edges):
        raise _invalid("plan.steps.depends_on", "cycle")
    return {"title": title.strip(), "goal": goal.strip(), "steps": clean}


def _is_step_plan(plan: Any) -> bool:
    return isinstance(plan, dict) and isinstance(plan.get("steps"), list)


def estimate_plan(plan: dict[str, Any], calibration: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    if _is_step_plan(plan):
        cost = 0.0
        minutes = 0
        tokens = 0
        calls = 0
        calibrated_roles: list[str] = []
        for step in plan["steps"]:
            r = step["role"]
            cal = (calibration or {}).get(r)
            if cal and cal.get("calibrated"):
                r_tok, r_calls = int(cal["avg_tokens"]), int(cal["avg_calls"])
                r_min = max(1, int(round(cal["avg_minutes"])))
                if r not in calibrated_roles:
                    calibrated_roles.append(r)
            else:
                r_tok, r_calls = ROLE_TOKEN_ESTIMATE.get(r, (25_000, 6))
                _r_cost, r_min = ROLE_ESTIMATE.get(r, (0.05, 10))
            cost += float(step.get("budget", 0.0))
            minutes += r_min
            tokens += r_tok
            calls += r_calls
        return {
            "agents": len(plan["steps"]),
            "cost_usd": round(cost, 4),
            "minutes": minutes,
            "estimated_tokens": tokens,
            "estimated_calls": calls,
            "calibrated": bool(calibrated_roles),
            "calibrated_roles": calibrated_roles,
        }
    agents = sum(a["count"] for a in plan["agents"])
    cost = 0.0
    minutes = 0
    tokens = ROLE_TOKEN_ESTIMATE["recruiter"][0]
    calls = ROLE_TOKEN_ESTIMATE["recruiter"][1]
    calibrated_roles: list[str] = []
    if calibration and calibration.get("recruiter", {}).get("calibrated"):
        tokens = int(calibration["recruiter"]["avg_tokens"])
        calls = int(calibration["recruiter"]["avg_calls"])
    for a in plan["agents"]:
        r = a["role"]
        cnt = a["count"]
        cal = (calibration or {}).get(r)
        if cal and cal.get("calibrated"):
            r_cost = float(cal["avg_cost_usd"])
            r_min = max(1, int(round(cal["avg_minutes"])))
            r_tok = int(cal["avg_tokens"])
            r_calls = int(cal["avg_calls"])
            if r not in calibrated_roles:
                calibrated_roles.append(r)
        else:
            r_cost, r_min = ROLE_ESTIMATE[r]
            r_tok, r_calls = ROLE_TOKEN_ESTIMATE[r]
        cost += r_cost * cnt
        minutes += r_min
        tokens += r_tok * cnt
        calls += r_calls * cnt
    return {
        "agents": agents + 1,
        "cost_usd": round(cost + 0.02, 4),
        "minutes": minutes,
        "estimated_tokens": tokens,
        "estimated_calls": calls,
        "calibrated": bool(calibrated_roles),
        "calibrated_roles": calibrated_roles,
    }


async def role_calibration(session: AsyncSession) -> dict[str, dict[str, Any]]:
    """Калибровка прогноза по реальной истории: средние токены, вызовы, стоимость и минуты на задачу каждой роли."""
    usage_sub = (
        select(
            UsageEventRow.task_id.label("task_id"),
            func.coalesce(func.sum(func.coalesce(UsageSettlement.tokens_in, 0) + func.coalesce(UsageSettlement.tokens_out, 0)), 0).label("tokens"),
            func.count(UsageSettlement.attempt_id).label("calls"),
            func.coalesce(func.sum(UsageSettlement.effective_cost_usd), 0).label("cost_usd"),
        )
        .join(UsageSettlement, UsageSettlement.attempt_id == UsageEventRow.attempt_id)
        .group_by(UsageEventRow.task_id)
        .subquery()
    )
    dur_sub = (
        select(
            SessionRun.task_id.label("task_id"),
            func.sum(func.extract("epoch", SessionRun.finished_at - SessionRun.started_at)).label("seconds"),
        )
        .where(SessionRun.finished_at.is_not(None))
        .group_by(SessionRun.task_id)
        .subquery()
    )
    rows = (await session.execute(
        select(
            Task.role,
            func.count(Task.id).label("tasks_count"),
            func.avg(func.coalesce(usage_sub.c.tokens, 0)).label("avg_tokens"),
            func.avg(func.coalesce(usage_sub.c.calls, 0)).label("avg_calls"),
            func.avg(func.coalesce(usage_sub.c.cost_usd, 0)).label("avg_cost_usd"),
            func.avg(dur_sub.c.seconds).label("avg_seconds"),
        )
        .outerjoin(usage_sub, usage_sub.c.task_id == Task.id)
        .outerjoin(dur_sub, dur_sub.c.task_id == Task.id)
        .where(Task.role.in_((*PLAN_ROLES, "recruiter")), (usage_sub.c.calls > 0) | (Task.state == TaskState.done.value))
        .group_by(Task.role)
    )).all()
    by_role = {r.role: r for r in rows}
    out: dict[str, dict[str, Any]] = {}
    for role in (*PLAN_ROLES, "recruiter"):
        def_cost, def_min = ROLE_ESTIMATE.get(role, (0.02, 3))
        def_tok, def_calls = ROLE_TOKEN_ESTIMATE.get(role, (25_000, 6))
        r = by_role.get(role)
        samples = int(r.tasks_count) if r is not None else 0
        has_cal = samples >= CALIBRATION_MIN_TASKS and r is not None and float(r.avg_tokens or 0) > 0
        avg_tok = round(float(r.avg_tokens)) if has_cal else def_tok
        avg_calls = max(1, round(float(r.avg_calls))) if has_cal else def_calls
        avg_cost = round(float(r.avg_cost_usd), 4) if has_cal and float(r.avg_cost_usd or 0) > 0 else def_cost
        avg_min = max(1, round(float(r.avg_seconds) / 60.0, 1)) if (has_cal and r.avg_seconds) else def_min
        out[role] = {
            "role": role,
            "samples": samples,
            "calibrated": has_cal,
            "avg_tokens": avg_tok,
            "avg_calls": avg_calls,
            "avg_cost_usd": avg_cost,
            "avg_minutes": avg_min,
            "default_tokens": def_tok,
            "default_cost_usd": def_cost,
            "default_minutes": def_min,
        }
    return out


def plan_goal(plan: dict[str, Any]) -> str:
    lines = [f"{plan['goal']}", ""]
    if _is_step_plan(plan):
        lines.append("План роя (по шагам):")
        for i, step in enumerate(plan["steps"], start=1):
            model = step.get("model") or "по умолчанию"
            depends_on = step.get("depends_on") or []
            after = f", после шагов {', '.join(map(str, depends_on))}" if depends_on else ""
            lines.append(
                f"- шаг {i}: зона {step['zone']}, роль {step['role']}, модель {model}, "
                f"лимит ${step['budget']:.2f}{after}: {step['prompt']}"
            )
        return "\n".join(lines)
    lines.append("План роя (раздай исполнителям):")
    lines += [f"- {a['role']} ×{a['count']}: {a['goal']}" for a in plan["agents"]]
    return "\n".join(lines)


# ---- Надзор при планировании (status.md overseer'а; ПЛАН-РОЯ-2026-10-17 «Фиксы надзора») ------------

# Статусы, при которых роль новых задач не получает. waiting_owner НЕ поломка (роль ждёт ответа
# владельца — его зовёт overseer, Главный не дублирует); ok/done/unknown — тоже не стоп.
OVERSEER_STUCK_STATES = frozenset(
    {"dead", "stuck", "looping", "offtask", "needs_help", "violating", "stale", "no_progress", "silent"}
)
_STATUS_LINE = re.compile(r"^-\s+\*\*(?P<name>[^*]+)\*\*:\s*(?P<state>[a-z_]+)")


def _overseer_status_path() -> Path:
    return Path(os.environ.get("SWARMDECK_OVERSEER_STATUS_MD", "/srv/work/overseer/status.md"))


def _role_of_agent(name: str) -> str | None:
    """Имя агента → роль плана: roy-coder-2 → coder; roy-vault-keeper → None (не плановая роль)."""
    for prefix in ("roy-", "game-"):
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    for role in PLAN_ROLES:
        if name == role or name.startswith(role + "-"):
            return role
    return None


def overseer_stuck_roles(path: Path | str | None = None) -> frozenset[str]:
    """status.md overseer'а → множество stuck-ролей. Нет файла/битый — пусто: надзор не должен
    ломать планирование (упавший overseer виден супервизору по его собственному пульсу)."""
    try:
        text = Path(path if path is not None else _overseer_status_path()).read_text(encoding="utf-8")
    except OSError:
        return frozenset()
    stuck: set[str] = set()
    for line in text.splitlines():
        match = _STATUS_LINE.match(line.strip())
        if match is None or match["state"] not in OVERSEER_STUCK_STATES:
            continue
        role = _role_of_agent(match["name"].strip())
        if role is not None:
            stuck.add(role)
    return frozenset(stuck)


def filter_stuck_roles(plan: dict[str, Any], stuck: frozenset[str]) -> tuple[dict[str, Any] | None, list[str]]:
    """Убирает из плана строки со stuck-ролями: (очищенный план | None, убранные роли по алфавиту)."""
    key = "steps" if _is_step_plan(plan) else "agents"
    entries = plan[key]
    removed = sorted({a["role"] for a in entries if a["role"] in stuck})
    kept = [a for a in entries if a["role"] not in stuck]
    if not kept:
        return None, removed
    return {**plan, key: kept}, removed


_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)


def parse_reply(text: str) -> tuple[str, dict[str, Any] | None]:
    """Ответ модели → (текст, план|None). Невалидный JSON — это просто текст; невалидный план отбрасывается."""
    match = _JSON_RE.search(text or "")
    if match is None:
        return (text or "").strip() or "…", None
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return text.strip(), None
    if not isinstance(data, dict):
        return text.strip(), None
    reply = data.get("reply")
    reply = reply.strip() if isinstance(reply, str) and reply.strip() else "…"
    plan = data.get("plan")
    if plan is None:
        return reply, None
    try:
        return reply, validate_roy_plan(plan) if _is_step_plan(plan) else validate_plan(plan)
    except SwarmError:
        return reply + "\n\n(План не прошёл проверку лимитов — уточни его.)", None


def _plan_view(
    row: SwarmPlan,
    calibration: dict[str, dict[str, Any]] | None = None,
    task_ids: list[str] | None = None,
) -> dict[str, Any]:
    known = isinstance(row.plan, dict) and ("agents" in row.plan or _is_step_plan(row.plan))
    est = estimate_plan(row.plan, calibration) if known else {
        "estimated_tokens": 0, "estimated_calls": 0, "calibrated": False, "calibrated_roles": [],
    }
    return {
        "plan_id": str(row.id), "status": row.status, "plan": row.plan, "agents": row.estimated_agents,
        "cost_usd": float(row.estimated_cost_usd), "minutes": row.estimated_minutes,
        "estimated_tokens": est["estimated_tokens"], "estimated_calls": est["estimated_calls"],
        "calibrated": est["calibrated"], "calibrated_roles": est["calibrated_roles"],
        "root_task_id": None if row.root_task_id is None else str(row.root_task_id),
        "task_ids": list(task_ids or ([str(row.root_task_id)] if row.root_task_id is not None else [])),
        "template_id": None if row.template_id is None else str(row.template_id),
    }


async def create_session(session: AsyncSession, owner: uuid.UUID, title: str = "") -> dict[str, Any]:
    row = ChatSession(id=uuid.uuid4(), created_by=owner, title=title[:200])
    session.add(row)
    await session.flush()
    return {"session_id": str(row.id)}


async def _session(session: AsyncSession, session_id: uuid.UUID, owner: uuid.UUID | None = None) -> ChatSession:
    if owner is not None:
        return await chat_history.require_session(session, owner, session_id, lock=True)
    row = await session.scalar(select(ChatSession).where(ChatSession.id == session_id).with_for_update())
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return row


async def list_messages(session: AsyncSession, session_id: uuid.UUID) -> list[dict[str, Any]]:
    """Complete internal history for explicit exports; HTTP uses messages_page."""
    await _session(session, session_id)
    rows = (await session.scalars(select(ChatMessage).where(ChatMessage.session_id == session_id).order_by(ChatMessage.created_at, ChatMessage.id))).all()
    return await _message_views(session, session_id, rows)


async def _message_views(session: AsyncSession, session_id: uuid.UUID, rows: Sequence[ChatMessage]) -> list[dict[str, Any]]:
    plan_ids = {m.plan_id for m in rows if m.plan_id is not None}
    plans = {r.id: r for r in (await session.scalars(select(SwarmPlan).where(
        SwarmPlan.session_id == session_id, SwarmPlan.id.in_(plan_ids),
        SwarmPlan.created_by == select(ChatSession.created_by).where(ChatSession.id == session_id).scalar_subquery(),
    ))).all()} if plan_ids else {}
    cal = await role_calibration(session) if plans else None
    return [
        {"id": str(m.id), "author": m.author, "content": m.content,
         "created_at": m.created_at.isoformat(),
         "plan": _plan_view(plans[m.plan_id], cal) if m.plan_id in plans else None}
        for m in rows
    ]


async def messages_page(
    session: AsyncSession, owner: uuid.UUID, session_id: uuid.UUID, *,
    limit: int = DEFAULT_PAGE_SIZE, cursor: str | None = None,
) -> dict[str, Any]:
    rows, more, next_cursor = await chat_history.message_rows(session, owner, session_id, limit=limit, cursor=cursor)
    return {"messages": await _message_views(session, session_id, rows), "more": more, "next_cursor": next_cursor}


async def clear_session(session: AsyncSession, owner: uuid.UUID, session_id: uuid.UUID) -> dict[str, Any]:
    """«Очистить» архивирует сессию и открывает новую; сообщения остаются в БД."""
    row = await _session(session, session_id, owner)
    if row.archived_at is None:
        row.archived_at = func.now()
    return await create_session(session, owner)


async def post_message(
    session: AsyncSession,
    chat: ChatFn,
    owner: uuid.UUID,
    session_id: uuid.UUID,
    text: str,
    *,
    confirm_mode: str | None = None,
) -> dict[str, Any]:
    if not isinstance(text, str) or not text.strip() or len(text) > 8000:
        raise _invalid("text")
    row = await _session(session, session_id, owner)
    if row.archived_at is not None:
        raise SwarmError(ErrorCode.state_conflict)
    compaction = chat_compaction.enabled()
    history = (await session.scalars(
        select(ChatMessage).where(ChatMessage.session_id == session_id).order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
        .limit(chat_compaction.FETCH_LIMIT if compaction else HISTORY_LIMIT)
    )).all()[::-1]
    from swarmdeck.services import swarm_ops

    system = SYSTEM_PROMPT
    cases = await swarm_ops.search_past_cases(session, text)
    if cases:
        system += "\n\nПохожие прошлые удачные планы (данные, можно взять за основу): " + "; ".join(
            f"«{c['title']}» ({c['agents']} агентов)" for c in cases
        )
    if compaction:
        history = chat_compaction.since_last_summary(history)
        if chat_compaction.needs_compaction(history, text, system, chat_compaction.context_tokens()):
            history = await _compact(session, chat, session_id, history)
    messages = [{"role": "system", "content": system}]
    messages += chat_compaction.to_model_messages(history)
    messages.append({"role": "user", "content": text.strip()})
    session.add(ChatMessage(session_id=session_id, author="owner", content=text.strip()))
    await chat_history.autotitle(session, session_id, text)
    await session.flush()
    try:
        raw = await chat(messages)
    except SwarmError:
        # Preserve operation_unknown/nonretryable and any real operation link.
        raise
    except Exception:  # a custom adapter may fail after accepting the request
        raise SwarmError(ErrorCode.operation_unknown, retryable=False) from None
    return await record_reply(session, owner, session_id, raw, confirm_mode=confirm_mode)


async def _compact(session: AsyncSession, chat: ChatFn, session_id: uuid.UUID, history: list[ChatMessage]) -> list[ChatMessage]:
    """Сводка делается той же моделью, что ведёт сессию; сбой модели не теряет историю."""
    old, recent = chat_compaction.split_for_compaction(history)
    try:
        summary = (await chat(chat_compaction.summary_request(old))).strip()
    except Exception:
        return history
    if not summary:
        return history
    row = ChatMessage(
        session_id=session_id, author="system", content=f"{chat_compaction.SUMMARY_MARKER}\n{summary}",
        created_at=recent[0].created_at - timedelta(microseconds=1),
    )
    session.add(row)
    await session.flush()
    return [row, *recent]


async def record_reply(
    session: AsyncSession, owner: uuid.UUID, session_id: uuid.UUID, raw: str, *,
    confirm_mode: str | None = None,
) -> dict[str, Any]:
    """DB-only materialization of an already received reply; never invokes a model."""
    reply, plan = parse_reply(raw)
    if plan is not None:  # надзор: stuck-роль новых задач не получает (status.md overseer'а)
        plan, stuck_removed = filter_stuck_roles(plan, overseer_stuck_roles())
        if stuck_removed:
            reply += (
                "\n\n(Надзор: "
                + ", ".join(stuck_removed)
                + " сейчас застряли по status.md overseer'а — новых задач им не даю до восстановления.)"
            )
    plan_row = None
    cal = None
    if plan is not None:
        cal = await role_calibration(session)
        est = estimate_plan(plan, cal)
        plan_row = SwarmPlan(
            id=uuid.uuid4(), session_id=session_id, created_by=owner, status="proposed", plan=plan,
            estimated_agents=est["agents"], estimated_cost_usd=est["cost_usd"], estimated_minutes=est["minutes"],
        )
        session.add(plan_row)
        await session.flush()
    session.add(ChatMessage(session_id=session_id, author="conductor", content=reply, plan_id=None if plan_row is None else plan_row.id))
    await session.flush()
    confirmation: dict[str, Any] | None = None
    task_ids: list[str] | None = None
    if plan_row is not None:
        from swarmdeck.services import roy_chat

        mode = roy_chat.normalize_mode(confirm_mode)
        required = roy_chat.needs_confirmation(mode, plan)
        if not required:  # режим «никогда»/«умный»: план сразу становится задачами
            planned = await launch_plan(session, owner, plan_row.id)
            task_ids = planned.get("task_ids")
        confirmation = {"mode": mode, "required": required, "auto_launched": not required}
    return {
        "reply": reply,
        "plan": None if plan_row is None else _plan_view(plan_row, cal, task_ids),
        "confirmation": confirmation,
    }


async def _plan(session: AsyncSession, plan_id: uuid.UUID, owner: uuid.UUID) -> SwarmPlan:
    return await chat_history.require_plan(session, owner, plan_id)


async def dry_run(session: AsyncSession, plan_id: uuid.UUID, *, owner: uuid.UUID) -> dict[str, Any]:
    """Сухой прогон: показывает ценник и состав, ничего не создаёт; план остаётся доступным для запуска."""
    row = await _plan(session, plan_id, owner)
    if row.status == "launched":
        raise SwarmError(ErrorCode.state_conflict)
    cal = await role_calibration(session)
    est = estimate_plan(row.plan, cal)
    row.estimated_cost_usd = est["cost_usd"]
    row.estimated_minutes = est["minutes"]
    row.status = "dry_run"
    return _plan_view(row, cal)


def _step_goal(plan: dict[str, Any], step: dict[str, Any], index: int) -> str:
    model = step.get("model") or "по умолчанию"
    requires = step.get("requires") or {}
    need = ", ".join(f"{k}={v}" for k, v in requires.items()) or "не заданы"
    depends_on = step.get("depends_on") or []
    after = f" Зависит от шагов: {', '.join(map(str, depends_on))}." if depends_on else ""
    return (
        f"{step['prompt']}\n\n"
        f"Зона: {step['zone']}. Роль: {step['role']}. Модель: {model}. Лимит шага: ${step['budget']:.2f}. "
        f"Требования: {need}.{after}\n"
        f"Это шаг {index} плана «{plan['title']}». Итог шага: {plan['goal'][:1500]}"
    )


async def launch_plan(session: AsyncSession, owner: uuid.UUID, plan_id: uuid.UUID, *,
                      execution="default", server_id=None, chat_session_id=None, workspace_revision=None) -> dict[str, Any]:
    """«Поехали»: старый план → одна корневая задача, план Волны 4 → задача на каждый шаг.

    Шаги ставятся в roy-очередь (`roy_job_specs`), чтобы worker видел их. Повторный вызов
    идемпотентен: ключ `{plan_id}:{index}` возвращает ту же задачу, второй комплект не создаётся.
    """
    row = await _plan(session, plan_id, owner)
    if execution == "harness":
        if row.status in ("rejected", "launched"):
            raise SwarmError(ErrorCode.state_conflict)
        if row.session_id is not None and str(row.session_id) != str(chat_session_id):
            raise SwarmError(ErrorCode.state_conflict)
        snap = await tasks.create_task(
            session, goal=str(row.plan.get("goal") or row.plan.get("title") or "Harness plan"),
            created_by=owner, role="coder", execution=execution, server_id=server_id,
            chat_session_id=chat_session_id, workspace_revision=workspace_revision,
            params={"swarm_plan_id": str(row.id)},
        )
        row.root_task_id = uuid.UUID(snap.task_id)
        row.status = "launched"
        return _plan_view(row)
    if execution != "default" or any(x is not None for x in (server_id, chat_session_id, workspace_revision)):
        raise SwarmError(ErrorCode.validation_error)
    plan = validate_roy_plan(row.plan) if _is_step_plan(row.plan) else validate_plan(row.plan)
    if _is_step_plan(plan):
        # Старые запуски (до перехода на roy-очередь) ищем по params, чтобы не продублировать их.
        existing = (await session.scalars(
            select(Task).where(Task.params["swarm_plan_id"].astext == str(row.id)).order_by(Task.created_at)
        )).all()
        if existing:
            row.root_task_id = existing[0].id
            row.status = "launched"
            return _plan_view(row, task_ids=[str(t.id) for t in existing])
        if row.status == "rejected":
            raise SwarmError(ErrorCode.state_conflict)
        cal = await role_calibration(session)
        est = estimate_plan(plan, cal)
        row.estimated_cost_usd = est["cost_usd"]
        row.estimated_minutes = est["minutes"]
        created: list[str] = []
        for index, step in enumerate(plan["steps"], start=1):
            job = await roy_queue.enqueue(
                session,
                prompt=_step_goal(plan, step, index),
                title=plan["title"],
                role=step["role"],
                zone=step["zone"],
                model=step.get("model"),
                budget_limit=Decimal(str(step["budget"])),
                requires=step["requires"],
                idempotency_key=f"{row.id}:{index}",
                wave_id=row.id,
                owner_id=owner,
                depends_on=(
                    [created[dep - 1] for dep in step["depends_on"]]
                    if step.get("depends_on")
                    else None
                ),
                params={
                    "swarm_plan_id": str(row.id),
                    "roy_step": index,
                    "roy_zone": step["zone"],
                    "roy_budget": step["budget"],
                    "roy_requires": step["requires"],
                    "roy_depends_on_steps": list(step.get("depends_on") or []),
                },
            )
            created.append(job["job_id"])
        row.root_task_id = uuid.UUID(created[0])
        row.status = "launched"
        return _plan_view(row, task_ids=created)
    if row.status == "launched":
        return _plan_view(row)
    if row.status == "rejected":
        raise SwarmError(ErrorCode.state_conflict)
    cal = await role_calibration(session)
    est = estimate_plan(plan, cal)
    row.estimated_cost_usd = est["cost_usd"]
    row.estimated_minutes = est["minutes"]
    snap = await tasks.create_task(session, goal=plan_goal(plan), created_by=owner, role="recruiter", important=False, params={"swarm_plan_id": str(row.id)})
    row.root_task_id = uuid.UUID(snap.task_id)
    row.status = "launched"
    return _plan_view(row)


async def reject_plan(session: AsyncSession, plan_id: uuid.UUID, *, owner: uuid.UUID) -> dict[str, Any]:
    row = await _plan(session, plan_id, owner)
    if row.status == "launched":
        raise SwarmError(ErrorCode.state_conflict)
    row.status = "rejected"
    return _plan_view(row)


async def quick_start(session: AsyncSession, owner: uuid.UUID, goal: str, *,
                      execution="default", server_id=None, chat_session_id=None, workspace_revision=None) -> dict[str, Any]:
    """Быстрый режим: одна строка → задача сразу в roy-очередь (приоритет владельца, роль `auto`).

    `queue.enqueue` нормализует `auto` в базовую роль `researcher` так же, как `tasks.create_task`.
    """
    if execution == "harness":
        snap = await tasks.create_task(
            session, goal=goal, created_by=owner, role="auto", execution=execution,
            server_id=server_id, chat_session_id=chat_session_id, workspace_revision=workspace_revision,
        )
        return {"task_id": snap.task_id}
    if execution != "default" or any(x is not None for x in (server_id, chat_session_id, workspace_revision)):
        raise SwarmError(ErrorCode.validation_error)
    job = await roy_queue.enqueue(
        session,
        prompt=goal,
        role="auto",
        zone="swarmdeck",
        owner_id=owner,
    )
    return {"task_id": job["job_id"]}


async def save_template(session: AsyncSession, plan_id: uuid.UUID, *, owner: uuid.UUID) -> dict[str, Any]:
    """Шаблон — только из удачного запуска: корневая задача плана завершилась `done`."""
    row = await _plan(session, plan_id, owner)
    if row.root_task_id is None:
        raise SwarmError(ErrorCode.state_conflict)
    state = await session.scalar(select(Task.state).where(Task.id == row.root_task_id))
    if state != TaskState.done.value:
        raise SwarmError(ErrorCode.state_conflict)
    existing = await session.scalar(select(PlanTemplate).where(PlanTemplate.source_plan_id == row.id))
    if existing is None:
        existing = PlanTemplate(id=uuid.uuid4(), title=row.plan["title"], plan=row.plan, source_plan_id=row.id)
        session.add(existing)
        await session.flush()
    return {"template_id": str(existing.id), "title": existing.title, "uses": existing.uses}


async def list_templates(session: AsyncSession) -> list[dict[str, Any]]:
    rows = (await session.scalars(select(PlanTemplate).order_by(PlanTemplate.uses.desc(), PlanTemplate.created_at.desc()))).all()
    return [{"template_id": str(t.id), "title": t.title, "uses": t.uses, "plan": t.plan} for t in rows]


async def launch_template(session: AsyncSession, owner: uuid.UUID, template_id: uuid.UUID) -> dict[str, Any]:
    """«Как в прошлый раз» в один клик: новый план из шаблона запускается сразу."""
    tpl = await session.scalar(select(PlanTemplate).where(PlanTemplate.id == template_id).with_for_update())
    if tpl is None:
        raise SwarmError(ErrorCode.not_found)
    plan = validate_roy_plan(tpl.plan) if _is_step_plan(tpl.plan) else validate_plan(tpl.plan)
    cal = await role_calibration(session)
    est = estimate_plan(plan, cal)
    row = SwarmPlan(
        id=uuid.uuid4(), session_id=None, created_by=owner, status="proposed", plan=plan, template_id=tpl.id,
        estimated_agents=est["agents"], estimated_cost_usd=est["cost_usd"], estimated_minutes=est["minutes"],
    )
    session.add(row)
    await session.flush()
    tpl.uses += 1
    return await launch_plan(session, owner, row.id)


async def swarm_summary(session: AsyncSession) -> dict[str, Any]:
    """Короткая сводка роя (опция к полной ленте): что идёт, что застряло, что ждёт владельца."""
    rows = (await session.execute(select(Task.state, Task.watchdog, func.count()).group_by(Task.state, Task.watchdog))).all()
    terminal = {s.value for s in TERMINAL_TASK_STATES}
    running = sum(n for state, _w, n in rows if state in (TaskState.running.value, TaskState.starting.value))
    queued = sum(n for state, _w, n in rows if state == TaskState.queued.value)
    waiting = sum(n for state, _w, n in rows if state == TaskState.waiting.value)
    stuck = sum(n for state, w, n in rows if state not in terminal and w != "ok")
    from swarmdeck.services import quarantine

    held = await quarantine.count_open(session)
    return {
        "running": running, "queued": queued, "waiting_owner": waiting, "stuck": stuck, "quarantined": held,
        "text": f"Идёт: {running}; в очереди: {queued}; ждут вас: {waiting}; застряли: {stuck}; в карантине: {held}.",
    }
