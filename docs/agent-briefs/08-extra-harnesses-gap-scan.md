# Agent Brief 08 — Доп. разведка других харнессов (Wave 2, до клиентов)

## Роль субагента
`External Harness Gap-Scan & Architecture Scout`

## Когда запускать
**После** завершения Wave 1 (брифы `01`, `02`, `03`, `04`, `07`), но **до** финальной полировки клиентов (`05`, `06`).

## Что проверить дополнительно
Помимо `Flecten`, `Hermes`, `Antigravity`, `Claude Code` и `Codex`, посмотри свежие паттерны у других агентных харнессов:
1. **Zed ACP / OpenCode / Cline / Roo Code / Goose:**
   - Формат стриминга tool-calls, diff-применение (search/replace vs unified patch vs AST edit), checkpoints/snapshots на каждый ход.
   - Поддержка MCP Resources/Prompts/Apps (интерактивные UI-результаты тулов).
   - Контекстное сжатие (compaction) и деградация при длинных сессиях.
2. **Сверка с нашим обновлённым ядром (после Wave 1):**
   - Составь список: чего ещё не хватает в `harness/` и `backend/` перед заморозкой контракта `bridge-contract.json` для клиентов.

## Критерий готовности
- Отчёт в `docs/ports/extra-harnesses-gap-scan.md` с конкретными фичами, которые стоит добрать в ядро до старта Wave 3 (клиентов).
