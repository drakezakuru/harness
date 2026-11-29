# Hermes Agent Port Specification (`docs/ports/hermes-port-spec.md`)

Источник: `/home/deck/Desktop/reversea/hermes-reverse/` (`AGENT_LOOP.md`, `TOOLS.md`, `STATE_AND_MEMORY.md`, `GATEWAY.md`, `repo/`).

## 1. Изученные механизмы Hermes
1. **Byte-Stable 3-Tier Prompt Caching (`agent/system_prompt.py`, `agent/prompt_caching.py`):**
   - Разделение системного промпта на `stable` (идентичность, правила, контракт тулов), `context` (проектный контекст/скиллы) и `volatile` (память, время, окружение).
   - Отложенная расстановка cache breakpoints в самом конце сборки запроса, чтобы динамические вставки не ломали KV-prefix cache провайдера.
2. **Import-time Tool Registry (`tools/registry.py`, `model_tools.py`):**
   - Саморегистрация инструментов при импорте модуля с `check_fn` проверки доступности, TTL-кэшированием (30 с) и grace-окном при транзиентных сбоях (60 с).
3. **Фазовый `conversation_loop` и 3-протокольная нормализация (`agent/conversation_loop.py`, `agent/transports/`):**
   - Единый `NormalizedResponse` / `ToolCall` поверх Chat Completions, Anthropic Messages и Codex Responses.

## 2. Реализовано в ядре (`harness/src/harness/`)
- [`skills_kb.py`](../../harness/src/harness/skills_kb.py):
  - `PromptTiers(stable, context, volatile)` с `render()` и `stable_prefix_bytes()`.
  - Исправлена `attach_skills(messages, cfg, task)`: при наличии ведущего `system`-сообщения (`stable` префикс) скиллы вставляются **после** `messages[0]`, сохраняя байтовую стабильность префикса для KV-кэша.
- [`tool_registry.py`](../../harness/src/harness/tool_registry.py):
  - `ToolRegistry`, `ToolEntry`, `registry` с `register(..., check_fn=...)`, `get_definitions(...)`, `is_available(...)`, TTL-кэшем и grace-окном.
  - Авторегистрация встроенных тулов (`fs`, `browser` с `check_fn=_has_playwright`, `web`, `orchestration`).

## 3. Тесты
- `harness/tests/test_hermes_port.py`: проверка байтовой стабильности `messages[0]` при `attach_skills`, `PromptTiers`, `ToolRegistry` (`check_fn` gating, TTL и grace window).
