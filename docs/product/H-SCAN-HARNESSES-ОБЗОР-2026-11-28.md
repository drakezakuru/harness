# H-SCAN-HARNESSES — сравнительный обзор чужих харнессов и оркестраций

Дата: 2026-11-28. Пакет: `H-SCAN-HARNESSES`. Ветка: `autopilot/H-SCAN-HARNESSES`.

Цель: выписать конкретные паттерны из чужих харнессов/оркестраций, оценить применимость
к нашему харнессу (`harness/`, `src/hermesrooms/`, `backend/swarmdeck/`) и предложить задачи
на внедрение через `harness plan ingest`. **Код не копировался** — только идеи и архитектурные
решения; лицензии ниже проверены по официальным источникам до формулировки рекомендаций.
Где лицензия не подтверждена, копирование не предлагается вовсе.

## 1. Метод и источники

Исследовались официальные docs/README репозитории (сессия 2026-11-28, прямой HTTPS-доступ),
плюс уже имеющаяся в репозитории проверенная reference-инвентаризация Hermes
(`rooms/researcher/source/COPY-CANDIDATES.md`, `PROVENANCE.md`, `VERIFICATION.md`) и наш
старый табличный источник идей `harness/docs/ИСТОЧНИКИ-ИДЕЙ.md`.

| Система | Источник, с которого сняты факты | Лицензия | Что изучалось |
|---|---|---|---|
| Hermes Agent (Nous Research) | `https://github.com/NousResearch/hermes-agent` (README) + `https://api.github.com/search/repositories?q=hermes+user:NousResearch`; локально `rooms/researcher/source/` | MIT (Copyright 2025 Nous Research) | learning loop, skills, FTS5-память, cron, subagents, RPC-скрипты, terminal backends, delivery ledger, scoped provider registry, subagent lifecycle, control socket, readiness, authz, execution policy |
| Claude Code (Anthropic) | `https://code.claude.com/docs/en/overview`, `https://code.claude.com/docs/en/sub-agents.md` | проприетарный продукт — только идеи | встроенные Explore/Plan/general-purpose, subagent frontmatter, `model`/`effort`/`maxTurns`/`isolation: worktree`, `Agent(type)` allowlist, agent teams, background agents, hooks, skills, auto-memory, scheduled tasks |
| Codex CLI (OpenAI) | `https://github.com/openai/codex` (README), `https://developers.openai.com/codex/config-basic`, `https://developers.openai.com/codex/` (навигация по docs) | Apache-2.0 (README) | config precedence, `approval_policy`, `sandbox_mode`, permission profiles `:read-only`/`:workspace`/`:danger-full-access`, `web_search` cached/indexed/live, feature flags `multi_agent`/`hooks`/`goals`/`memories`, AGENTS.md, subagents, sandboxing |
| OpenCode (anomalyco) | `https://opencode.ai/docs/`, `https://opencode.ai/docs/agents/` | OSS; точная лицензия не подтверждена ( raw LICENSE — 404 ), код не копируется | `mode: primary/subagent/all`, built-ins build/plan/general/explore, permissions `allow/ask/deny` + last-match-wins, `steps` с финальным саммари, `subagent` allowlist, hidden compaction/title/summary, request overlays, MCP, plugins |
| AutoGen (Microsoft) | `https://github.com/microsoft/autogen` (README) | MIT (код), CC-BY-4.0 (доки); **проект архивирован**, преемник Microsoft Agent Framework | layered core/AgentChat/Extensions, `AgentTool` как вызов агента инструментом, `run_stream`, `max_tool_iterations`, group chat, Magentic-One |
| CrewAI | `https://github.com/crewAIInc/crewAI` (README) | MIT | Crews (автономия, role/goal/backstory) против Flows (event-driven state, `@start`/`@listen`/`@router`, `or_`/`and_`), hierarchical process с manager-делегированием, memory/knowledge, checkpointing, human input, structured output, A2A/MCP |
| LangGraph | `https://github.com/langchain-ai/langgraph` (README), `https://docs.langchain.com/oss/python/langgraph/...` | MIT | durable execution, human-in-the-loop interrupts (inspect/modify state), short/long-term memory, subgraphs, streaming, LangSmith tracing, Pregel-подход |
| Deep Agents (LangChain) | `https://docs.langchain.com/oss/python/deepagents/overview` | OSS (SDK на LangGraph) | planning `write_todos`, sync/async subagents с launch/check/update/cancel и mid-flight steering, `mode: isolated/fork`, virtual filesystem + declarative path permissions, skills по agentskills.io, AGENTS.md memory, summarization/offloading, prompt caching, `stream.subagents`, `interrupt_on` |
| smolagents (HuggingFace) | `https://github.com/huggingface/smolagents` (README) | Apache-2.0 | CodeAgent: действия как Python-код, −30% шагов против JSON tool-calls, `final_answer`, Hub tools/agents, sandbox (E2B/Modal/Blaxel/Docker), честное предупреждение, что LocalPythonExecutor не песочница |
| OpenHands Agent Canvas | `https://github.com/OpenHands/OpenHands` (README + LICENSE) | MIT (Copyright 2025 OpenHands contributors) | control center поверх нескольких бэкендов, ACP-агенты (Claude Code/Codex/Gemini/OpenCode), local/Docker/VM/cloud, automations по расписанию и webhook, Agent Server REST, `/alive` с видимым отказом, Docker-per-conversation |
| aider | `https://github.com/Aider-AI/aider` (README + LICENSE.txt) | Apache-2.0 | repo map для больших проектов, автоматический lint/test после каждой правки и починка, git-коммиты, speech/images/URL, IDE-режим |

Дополнительно учтены внутренние факты: `harness/docs/ИСТОЧНИКИ-ИДЕЙ.md` (уже принятые идеи
C/X/Z/O/S), `docs/состояние/*` по автопилоту, `harness/README.md` (`plan ingest`, distributed
gate, local-first/self-install, breakage reporting, heartbeat).

## 2. Матрица сравнения

| Система | Оркестрация / delegation | Планирование | Subagents | Lifecycle / durable | Skills / memory | Prompt / mode | Streaming | Review / HITL |
|---|---|---|---|---|---|---|---|---|
| Hermes | isolated subagents, RPC-скрипты, 6 terminal backends | авт. навыки из опыта | versioned lifecycle + HMAC handle | cron, возобновляемые сессии, FTS5 | learning loop, skills, USER/AGENTS.md, Honcho | `/model`, `/personality`, toolsets | streaming tool output | command approval, DM pairing |
| Claude Code | lead + subagents, agent teams, background | plan mode, TodoWrite | Explore/Plan/general-purpose, `maxTurns`, worktree isolation | hooks, resume, scheduled tasks | skills, auto-memory, CLAUDE.md | permission modes, effort, model aliases | typed transcript | diffs, plan review, hook gates |
| Codex CLI | `multi_agent`, subagents | goals (persisted) | subagents, AGENTS.md rules | sandbox lifecycle, pre-warm | memories (flag), AGENTS.md | approval_policy, sandbox_mode, profiles | CLI/TUI events | auto-review, approvals |
| OpenCode | primary/subagent/all, allowlist | Plan agent | general/explore, own permissions | session store | skills, AGENTS.md | `steps`, permission rules | UI events | `ask` permission |
| AutoGen | AgentTool, group chat, Magentic-One | manager agent | agents as tools | distributed runtime | state в core | system_message | `run_stream` | human input |
| CrewAI | Crews + Flows, hierarchical manager | task dependencies | role-based crew | checkpointing | memory/knowledge | role/goal/backstory | event-driven | human input, structured output |
| LangGraph | графы, subgraphs, multi-agent | state machine | гибко через граф | **durable execution**, resume | short/long-term memory | node-level | typed streams | **interrupts + правка состояния** |
| Deep Agents | `task` tool, sync/async subagents | `write_todos` (opt-in) | isolated/fork, steering | LangGraph checkpointer | skills progressive, AGENTS.md memory | prompt caching, middleware | **stream.subagents** | `interrupt_on` |
| smolagents | CodeAgent иерархии | код как план | multi-agent hierarchies | replay через memory | Hub tools/agents | system prompt/parser/executor | `stream_outputs` | `final_answer` |
| OpenHands | ACP-мультибэкенд, automations | workflow в Python | per-conversation sandbox | Agent Server, `/alive` | settings/conversations | LLM profiles | UI | session key, self-hosting |
| aider | один агент + git | repo map | — | git history | repo map | model flags | chat | lint/test loop |

## 3. Паттерны с приоритетами и точками применения

Приоритеты: **P0** — можно внедрять в каркас без продуктовых решений; **P1** — нужно планирование
и совместимость с текущими контрактами; **P2 (owner-gate)** — требует решения владельца
(память, топология COMMAND/team, самообучение). «Сейчас» — факт по коду этого worktree.

### P0

1. **Асинхронные дескрипторы субагентов** (Deep Agents: launch/check/update/cancel, mid-flight
   steering; Claude: background agents). Сейчас в `src/hermesrooms/tools.py:DaemonPool` есть
   только `submit()` и `shutdown()` — нет ручек, отмены и обновления задачи. Применимо напрямую:
   добавить `SubagentHandle` c `check/update/cancel`, сохранить contextvars и daemon-потоки.
   Точки: `src/hermesrooms/tools.py`, `src/hermesrooms/session.py`.

2. **Типизированные потоки с проекцией на каждого ребёнка** (Deep Agents `stream.subagents`,
   Claude typed transcript; наш `stream.py` уже различает final/new-segment/approval boundary).
   Расширить `stream.py` событием `subagent.{id}.message|tool|result`, не ломая старые пределы.
   Точки: `src/hermesrooms/stream.py`, `checks/real_scenario.py`.

3. **Правила доступа allow/ask/deny с last-match-wins и именованные профили** (OpenCode
   `permissions`, Codex `:read-only`/`:workspace`/`:danger-full-access`). У нас
   `src/hermesrooms/policy.py` — подписанная политика с digest, toolsets иapproval_mode, но
   без ресурсных правил и эффекта `ask`. Добавить третий эффект, сохранив подпись и откат.
   Точки: `src/hermesrooms/policy.py`, `tests/test_acceptance_misc.py` (AC-13).

4. **Бюджет шагов с финальным саммари** (OpenCode: на последнем шаге убрать инструменты и
   попросить модель подвести итог; наш стабильный приём «предел шагов + отдельный финальный ход»
   уже описан в `ИСТОЧНИКИ-ИДЕЙ.md`). Нужно закрепить в коде цикла и тесте, чтобы собранный
   контекст не терялся при исчерпании лимита. Точки: `backend/swarmdeck/agents/loop.py`.

5. **Idempotent breakage reporting** уже есть (`harness/README.md`: cause/detail/action,
   ключ идемпотентности, journal delivered=False) — это наш паттерн уровня P0, который мы уже
   внедрили раньше чужих аналогов. Действие: не переписывать, использовать как эталон совместимости.

### P1

6. **Strong→weak delegation по роли/типу задачи** (Claude: Haiku для Explore/web-fetch,
   `CLAUDE_CODE_SUBAGENT_MODEL`, `effort` на subagent; OpenCode: модель суб агента или
   наследование; Deep Agents: `model` на declarative subagent). Сейчас модель выбирается
   на уровне роли/провайдера. Предложить карту `role → model_class` с дешёвым дефолтом для
   read-only research и явным `inherit`. Точки: `backend/swarmdeck/agents/`, конфиг моделей.
   Выбор конкретной модели — решение владельца (поле помечено owner-gate в плане).

7. **Worktree-изоляция суб агента** (Claude `isolation: worktree` + запрет git вне worktree).
   Наш автопилот уже работает в git-worktree (ветки `autopilot/<ID>`); обобщить на дочерние
   задачи с проверкой перенаправления git в основной checkout. Точки: `harness/src/harness/distributed*`.

8. **Дробный durable resume** (LangGraph: возобновление с того места, где прервалось; Deep
   Agents: LangGraph checkpointer). У нас чекпоинт каждые 10 шагов + `run --resume`; добавить
   step-ledger и чекпоинт после каждого действия с fencing. Точки: `src/hermesrooms/session.py`,
   `harness/src/harness/session.py`.

9. **`write_todos` как инструмент планирования** (Deep Agents opt-in TodoListMiddleware,
   статусы pending/in_progress/completed в состоянии). Дать агенту структурированный план,
   видимый в UI и потоке; не делать обязательным. Точки: `backend/swarmdeck/agents/actions.py`,
   `src/hermesrooms/session.py`.

10. **Progressive disclosure skills** (Deep Agents/Hermes по agentskills.io: frontmatter навыков
    при старте, полное тело по требованию). Наш `src/hermesrooms/skills.py` загружает наборы;
    добавить индекс `name/description` и ленивую загрузку, mtime-кэш уже есть по логике.
    Точки: `src/hermesrooms/skills.py`, `licensed/hermes-reverse/repo/skills/`.

11. **Code-as-action как подтверждённый паттерн, а не эксперимент** (smolagents CodeAgent:
    −30% шагов). Наш пилот L8-CODE-ACTION уже дал `steps 1.0 против 4.0` (−3 шага) при
    реальной записи файлов. Действие: зафиксировать метрику как baseline-доказательство в
    документации и требовать её в новых piloting-отчётах; код менять не нужно.

### P2 — owner-gate

12. **Замкнутый цикл самообучения навыков и промптов** (Hermes learning loop,
    `hermes-agent-self-evolution` с DSPy+GEPA). Пока не внедрять: нужна политика affordability
    и одобрения владельца на изменение работающих промптов.

13. **Долговременная память и полнотекстовый поиск сессий** (Hermes FTS5 + LLM-summary +
    Honcho user model; Deep Agents AGENTS.md memory). В `ИСТОЧНИКИ-ИДЕЙ.md` прямо записано
    «память между запусками — решение владельца, не в первой версии». Требует решения владельца.

14. **Агент-команды и обмен сообщениями между сессиями** (Claude agent teams /
    cross-session messaging). Меняет топологию «рой/команда» — только по решению владельца.

15. **Cron-автоматизации с доставкой** (Hermes cron → любая платформа, Claude scheduled tasks,
    OpenHands automations). У нас есть таймеры и delivery ledger; связать их в единый
    физический конвейер — ожидаемо безowner-гейта, но после пунктов 1–3.

## 4. Чего сознательно не берём

| Идея | Почему |
|---|---|
| Event-sourced ядро AutoGen / group chat целиком | Проект архивирован; у нас свой цикл и JEV; инвазивный перенос не оправдан |
| CrewAI YAML/JSONC-скаффолдинг и AMP control plane | Свой конфиг и своя панель; AMP — коммерческий продукт |
| Замена рантайма на LangGraph | Дублирование durable-слоя и миграция всех агентов; берём только паттерны |
| Hermes `hermes_state`, SQLite `state.db`, gateway/платформы | У нас PostgreSQL, свой Telegram-бот и свои adapters; см. `COPY-CANDIDATES.md` раздел C |
| Проприетарный код Claude Code | Лицензия не позволяет копирование; только идеи из публичных docs |
| Любой код без проверки лицензии | В этой работе код не переносился; при переносе — MIT/Apache notice + пометка источника |

## 5. Связь с бэклогом

План-док: `harness/docs/ПЛАНЫ/H-SCAN-HARNESSES-ВНЕДРЕНИЕ.md`.
Машинный бэклог: `evidence/H-SCAN-HARNESSES-backlog.json`, полученный командой
`harness plan ingest`; digest `a03c2f1fed366f00349735cc8854eb1994dcd46818786d1445809e05e6480026`.
Итог: 18 пунктов (15 задач + 3 этапа), `auto=13`, `owner_gate=5`, `duplicates=0`.
Владелец/контроллер видит owner-gate пункты отдельно от automatic lane.
