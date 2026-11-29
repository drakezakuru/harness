# OVERNIGHT MASTER PLAN — Разбор чужих харнессов, доработка ядра и финальная полировка клиентов

Единый автономный план для `/goal` или `/teamwork`.
Рабочий репозиторий: `/home/deck/Desktop/harness-github` (ветка `main`, remote `https://github.com/drakezakuru/harness.git`).

---

## Правила выполнения (обязательно)
1. **Порядок волн строгий:** сначала **Wave 1 (ядро)** -> затем **Wave 2 (доп. разведка)** -> и только в конце **Wave 3 (клиенты)**.
2. **Не ломать существующие тесты и контракты:** после каждой волны прогонять `pytest`, `vitest` (`harness-app`), `tsc --noEmit` и `cargo test` (`harness-app/src-tauri` в `devbox`).
3. **Коммиты и пуш:** после каждой завершённой волны делать чистый `git commit` и `git push origin main`.
4. **Секреты:** никогда не коммитить `.env`, ключи, токены, `target/`, `node_modules/`, `dist/`, `.venv/`.

---

## Wave 1 — Разбор и перенос ядра чужих харнессов

### 1.1 Flecten (`https://github.com/AnnenkovLabs/flecten`)
- Сделай shallow-clone `https://github.com/AnnenkovLabs/flecten` в `/tmp/flecten-ref` (не в репо!).
- Изучи:
  - **Talker + Worker:** как отделяется быстрый ответ пользователю от фонового воркера.
  - **AST + BM25 sniper search и shared read cache:** дедупликация повторных чтений файлов и быстрый поиск по символам/функциям.
  - **Command Undo & Quote-Verified Memory:** откат последствий shell-команд и запрет сохранения фактов в память без цитаты.
- **Что внедрить в ядро (`harness/src/harness/`):**
  - Модуль `code_search.py` (быстрый AST + BM25 поиск символов/функций в проекте без тяжёлых внешних зависимостей) + unit-тесты.
  - Shared read cache в runtime-цикле (чтобы повторное чтение неизменённого файла не тратило токены).
  - Спецификация `docs/ports/flecten-port-spec.md`.

### 1.2 Hermes Agent (`/home/deck/Desktop/reversea/hermes-reverse`)
- Изучи `AGENT_LOOP.md`, `TOOLS.md`, `STATE_AND_MEMORY.md`, `GATEWAY.md` и исходники в `/home/deck/Desktop/reversea/hermes-reverse/repo/`.
- **Что внедрить в ядро:**
  - **Byte-stable 3-tier prompt caching:** проверь `skills_kb.attach_skills` и сборку системного промпта в `harness/`, вынеси стабильный префикс (`stable`) отдельно от динамических (`context`/`volatile`), чтобы подгрузка скиллов не сбивала KV/prefix-кэш провайдера.
  - **Import-time tool registry (`check_fn`):** декларативная проверка доступности тулов.
  - Спецификация `docs/ports/hermes-port-spec.md` + pytest-тест на стабильность системного префикса.

### 1.3 Antigravity App (`/home/deck/Desktop/reversea/antigravity-re`)
- Изучи `REPORT.md`, `PROTO-AUDIT-REPORT.md`, `UI-SWARM-REPORT.md`.
- **Что внедрить в ядро:**
  - **`swarm_monitor` (сторож застоя):** в `controller/` / `backend/swarmdeck/` добавь детектор зависших воркеров (по таймстампу/seq без прогресса) и авто-сигнал на разблокировку/перезапуск.
  - **`swarm_narrator` сводка (`view.json`):** структурированный snapshot состояния роя для UI.
  - Спецификация `docs/ports/antigravity-port-spec.md` + pytest-тесты на stall-monitor.

### 1.4 Claude Code / Codex Hooks & Cross-Harness Skills (`/home/deck/Desktop/reversea/REVERSES-2026-10-19`)
- Изучи `РЕКОМЕНДАЦИЯ-ДЛЯ-ХАРНЕССА.md` и `CLAUDE/` + `CODEX/`.
- **Что внедрить в ядро:**
  - **Hook-движок (4 события):** `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop` в `harness/`.
  - Подключи на `UserPromptSubmit` реальный авто-хук `Z.A.E.B.A.L` (признаки зацикливания/раздражения -> self-audit шаг).
  - Доработай `harness/src/harness/skills_marketplace.py`:
    - флаг `--target <harness|claude|codex|antigravity|hermes|all>` в `harness skills install`,
    - скрипт `scripts/sync-skills-index.py`, который автоматически обновляет `sha256` в `skills/skills-index.json` и `.claude-plugin/marketplace.json`.
  - Покрой всё pytest-тестами.

### 1.5 Безопасность и Quote-Verified память
- Проведи аудит `harness-app/src-tauri/src/{bridge.rs,guard.rs,runner.rs}`:
  - добавь redactor-фильтр секретов (`gho_`, `sk-`, `Bearer `, `HARNESS_OWNER_PASSWORD`) для `stderr_tail` и ошибок + Rust-тесты в `cargo test`.
- В `harness/src/harness/memory_runtime.py`:
  - добавь проверку `source_ref` / цитаты при авто-сохранении фактов (quote-verified memory) + pytest-тест.
- Отчёт в `docs/ports/security-audit.md`.

**Проверка Wave 1:** `pytest` (в `harness/`), `cargo test` (в `harness-app/src-tauri` через `devbox`), коммит и пуш в `origin main`.

---

## Wave 2 — Доп. разведка других харнессов (перед заморозкой API)

- Проверь паттерны из **OpenCode**, **Cline / Roo Code**, **Zed ACP**, **Goose** и **MCP Apps**:
  - формат diff/patch применения (search/replace vs unified diff),
  - checkpoints/snapshots на каждый ход,
  - интерактивные UI-результаты тулов (MCP Apps / Generative UI),
  - compaction длинных сессий.
- Оформи отчёт `docs/ports/extra-harnesses-gap-scan.md` и добери в `harness/` и `harness-app/src/shared/bridge-contract.json` все недостающие backend/CLI возможности до начала Wave 3.
- Прогони тесты, закоммить и запушь в `origin main`.

---

## Wave 3 — Клиенты (ТОЛЬКО В САМОМ КОНЦЕ, поверх готового ядра!)

### 3.1 Клиент 1: Desktop (Tauri v2 + React 19) — `harness-app/`
- Изучи дизайн Flecten (`docs/assets/desktop.png`), Antigravity Overview и Claude Desktop.
- Реализуй:
  - дизайн-систему (CSS-токены светлой/тёмной темы, чистая типографика, сворачиваемые блоки tool/step вызовов) в `src/renderer/style.css`, `LeftDock.tsx`, `Center.tsx`, `RightInspector.tsx`;
  - переключатель **`Agent | IDE`** в шапке (режим `Agent` — чат + карточки прогресса + Swarm Overview; режим `IDE` — диффы/изменения/терминал/воркеры);
  - безопасный рендер интерактивных HTML-карточек ответов (`InteractiveReplyCard`, sandboxed iframe / строгий sanitizer + `postMessage` обратно в `workspace.tsx`);
  - отображение текущего permission-режима и статуса роя (`swarm_narrator`).
- Сохрани 100% прохождение всех существующих 33 `vitest`-тестов и добавь новые UI-тесты.
- Пересобери Tauri `.AppImage` в `devbox` (`npx --yes @tauri-apps/cli@2 build --bundles appimage`).

### 3.2 Клиент 2: CLI / TUI — `harness/src/harness/tui/`
- Составь `docs/ports/client-parity-matrix.md` (сравнение Desktop ↔ CLI/TUI).
- Добавь в `chat_repl.py`:
  - slash-команды (`/model`, `/skills`, `/branch`, `/undo`, `/status`, `/mode`),
  - поддержку словаря терминов проекта (`dictionary`),
  - ветвление чата (chat branches) и неблокирующий индикатор прогресса воркера.
- Покрой pytest-тестами.

---

## Финальная проверка и сдача
1. Прогнать все тесты:
   - `cd /home/deck/Desktop/harness-github/harness && uv run --with pytest python -m pytest -v`
   - `export PATH="/home/deck/.nvm/versions/node/v24.22.3/bin:$PATH" && cd /home/deck/Desktop/harness-github/harness-app && npx --yes pnpm@10.34.9 typecheck && npx --yes pnpm@10.34.9 test && npx --yes pnpm@10.34.9 build`
   - `distrobox enter devbox -- bash -c "cd /home/deck/Desktop/harness-github/harness-app/src-tauri && cargo test"`
2. Написать итоговый отчёт в `docs/ports/SUMMARY.md` со списком всех реализованных фич, путей к артефактам (включая обновлённый `.AppImage`) и результатов тестов.
3. Закоммитить и запушить всё в `https://github.com/drakezakuru/harness.git` (`main`).
