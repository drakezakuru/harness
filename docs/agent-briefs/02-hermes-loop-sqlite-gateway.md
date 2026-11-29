# Agent Brief 02 — Hermes Agent (`/home/deck/Desktop/reversea/hermes-reverse`)

## Роль субагента
`Hermes Core Loop & SQLite/Gateway Architect`

## Источники (уже локально)
- `/home/deck/Desktop/reversea/hermes-reverse/README.md`
- `/home/deck/Desktop/reversea/hermes-reverse/AGENT_LOOP.md`
- `/home/deck/Desktop/reversea/hermes-reverse/TOOLS.md`
- `/home/deck/Desktop/reversea/hermes-reverse/STATE_AND_MEMORY.md`
- `/home/deck/Desktop/reversea/hermes-reverse/GATEWAY.md`
- Исходники: `/home/deck/Desktop/reversea/hermes-reverse/repo/`

## Что именно разобрать и как перенести
1. **Фазовый `conversation_loop` и 3-протокольная нормализация:**
   - Разбери `agent/conversation_loop.py` (`turn_*.py` verdict-датаклассы) и `agent/transports/` (`NormalizedResponse`/`ToolCall` для Chat Completions, Anthropic Messages, Codex Responses).
   - Сравни с текущим циклом в `harness/src/harness/` и распиши рефакторинг с сохранением наших инвариантов.
2. **Byte-Stable 3-Tier Prompt Caching:**
   - Изучи сборку системного промпта из `stable / context / volatile` tier'ов и отложенную расстановку cache breakpoints.
   - Проверь, как у нас сейчас работает `skills_kb.attach_skills` — убедись, что подгрузка скиллов не ломает prefix-cache (скиллы должны попадать в context/volatile tier или в отдельное сообщение после стабильного префикса).
3. **SQLite WAL + FTS5 (State Engine):**
   - Изучи `SessionDB` (WAL, `BEGIN IMMEDIATE`, read-only pool, FTS5 с trigram, turn lease).
   - Сравни с нашими PostgreSQL/SQLite слоями в `backend/` и `harness/`.
4. **Import-time Tool Registry (`check_fn`):**
   - Перенеси паттерн саморегистрации инструментов с `check_fn` доступности вместо жёстких статических списков.

## Критерий готовности
- Спецификация в `docs/ports/hermes-port-spec.md`.
- Патч в `harness/src/harness/skills_kb.py` (если нужно для сохранения prefix-cache) + pytest-тест.
