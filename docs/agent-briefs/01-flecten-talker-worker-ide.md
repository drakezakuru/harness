# Agent Brief 01 — Flecten (`AnnenkovLabs/flecten`)

## Роль субагента
`Flecten Architecture & UX Researcher + Porting Planner`

## Источник для изучения
- Репозиторий: `https://github.com/AnnenkovLabs/flecten` (можно клонировать shallow в `/tmp/flecten-ref` для чтения исходников `src/`, `shared/`, `ui/`, `prompts/`, `connectors/`).
- Цель в нашем репо: `harness/`, `harness-app/src/renderer/`, `harness-app/src-tauri/`.

## Что именно разобрать и как перенести
1. **Talker + Worker (двухконтурный цикл):**
   - Изучи, как Flecten отделяет быстрый `Talker` (<1s ответ пользователю) от фонового `Worker` (правка файлов, тесты, сборка).
   - Спроектируй интеграцию в `harness/src/harness/` и UI-вкладку `Worker activity` в `harness-app/src/renderer/`.
2. **Sniper Search (AST + BM25) и Shared Read Memory:**
   - Изучи поиск функций по AST + BM25 (25–40 мс) и дедупликацию повторных чтений файлов между шагами.
   - Предложи модуль `harness/src/harness/code_search.py` (без тяжёлых зависимостей или через tree-sitter/ast) для сокращения расхода токенов.
3. **Interactive HTML Replies + Two-Way Actions:**
   - Изучи формат интерактивных HTML-карточек (KPI-плитки, таблицы, кнопки действий `Next step`, клик по которым уходит обратно агенту).
   - Спроектируй безопасный рендер (sandboxed iframe / strict sanitizer) в `harness-app/src/renderer/core/Center.tsx`.
4. **Quote-Verified Memory & Command Undo:**
   - Изучи, как Flecten запрещает выдуманную память (каждый факт привязан к цитате) и как делает откат не только файлов, но и shell-команд.

## Критерий готовности
- Отчёт в `docs/ports/flecten-port-spec.md` с конкретными файлами, интерфейсами и diff-планом.
- Прототип минимум 1 фичи (например, AST+BM25 search или shared read cache) с pytest-тестами.
