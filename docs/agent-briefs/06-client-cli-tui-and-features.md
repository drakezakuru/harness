# Agent Brief 06 — Клиент 2: CLI / TUI и Функциональный паритет клиентов

## Роль субагента
`CLI / TUI Experience & Feature-Parity Engineer`

## Что сравниваем (источники)
- **Hermes CLI / Ink TUI** (`/home/deck/Desktop/reversea/hermes-reverse/GATEWAY.md`, `CLI_CONFIG_PLUGINS_CRON.md`, `repo/ui-tui/`):
  - Живой streaming-вывод в терминале, slash-команды, переключение моделей/профилей, встроенный gateway-режим.
- **Flecten** (`AnnenkovLabs/flecten`):
  - **Ветвление чата (Chat Branches)** как в ChatGPT: можно откатиться на любой ход и пойти по другой ветке без потери истории.
  - **Откат (Undo / Rollback)** не только файлов (`sync.apply` rollback), но и превью последствий shell-команд.
  - **10-second providers**: быстрая смена провайдера/модели прямо из UI/CLI без перезапуска.
  - **Словарь сленга/терминов проекта** (`Dictionary`, как 114-термовый словарь в Flecten — чтобы модель понимала локальный жаргон пользователя, например «рой», «харнесс», «дофамин», «откат»).
- **Codex CLI & Claude Code** (`/home/deck/Desktop/reversea/REVERSES-2026-10-19/`):
  - Интерактивный дифф в терминале, быстрые пресеты проверок, неблокирующий ввод пока воркер работает.

## Наш текущий код
- `harness/src/harness/cli.py`
- `harness/src/harness/tui/` (`chat_repl.py` и др.)
- `harness-app/src/shared/bridge-contract.json`
- `harness-app/src/renderer/screens/index.tsx`

## Конкретные задачи
1. **Матрица паритета двух клиентов (`docs/ports/client-parity-matrix.md`):**
   - Сопоставь все фичи между **Desktop-клиентом (`harness-app`)** и **CLI/TUI (`harness`)**: чат, ветки, диффы, откат, модели/ключи, бюджет, рой/серверы, скиллы, approvals.
   - Выдели, чего не хватает в TUI по сравнению с Desktop и наоборот.
2. **Ветки диалога (Chat Branches) и Поиск по истории:**
   - Спроектируй хранение дерева сообщений (`parent_message_id` / `branch_id`) в `harness` и переключение веток в обоих клиентах.
3. **Project Dictionary (Словарь терминов проекта):**
   - Спроектируй лёгкий `dictionary.json` / `[dictionary]` в конфиге + команду `harness dict add/list`, которая подмешивает короткий глоссарий в volatile/context tier промпта.
4. **Live TUI + Быстрое переключение моделей:**
   - Опиши/реализуй улучшение `harness/src/harness/tui/chat_repl.py`: slash-команды (`/model`, `/skills`, `/branch`, `/undo`, `/status`) и неблокирующий прогресс-индикатор.

## Критерий готовности
- `docs/ports/client-parity-matrix.md` готов.
- Реализован минимум 1 функциональный блок (например, `dictionary` или slash-команды в `chat_repl.py`) с pytest-тестами.
