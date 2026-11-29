# Agent Brief 07 — Безопасность, Гранулярные Approvals и Телеметрия

## Роль субагента
`Security Boundary & Telemetry Engineer`

## Что сравниваем (источники)
- **Antigravity App** (`/home/deck/Desktop/reversea/antigravity-re/REPORT.md`, `PROTO-AUDIT-REPORT.md`):
  - Передача секретов только через `stdin` / `env` (никогда в `argv`).
  - Loopback-only локальные мосты с CSRF-токеном и pinned TLS.
  - Явные правила безопасности на тулах (`agy_tool_safety`, запрет обхода песочницы/доступов).
- **Hermes Agent** (`/home/deck/Desktop/reversea/hermes-reverse/SECURITY.md`, `TOOLS.md`):
  - Многослойная защита (approvals, path guards, allowlists, redaction секретов в логах/ошибках).
- **Flecten** (`AnnenkovLabs/flecten`):
  - **Quote-verified memory (0 invented memories):** ни один факт в памяти агента не сохраняется без прямой цитаты/источника (file:line или вывод команды).
- **Claude Code** (`REVERSES-2026-10-19/CLAUDE/`):
  - 6 permission-режимов (`default`, `acceptEdits`, `plan`, `bypassPermissions`, и т.д.).

## Наш текущий код
- `harness-app/src-tauri/src/{bridge.rs,guard.rs,runner.rs,ipc.rs,contract.rs}`
- `harness-app/src/shared/bridge-contract.json`
- `harness/src/harness/{memory_runtime.py,skills_marketplace.py}`

## Конкретные задачи
1. **Аудит Rust/Tauri v2 моста:**
   - Проверь `src-tauri/src/*.rs` на:
     - утечки `HARNESS_OWNER_PASSWORD` в `stderr_tail` / логи / `BridgeError`,
     - path traversal и symlink-атаки в `guard.rs`,
     - таймауты и корректное убийство дочерних процессов (`kill_on_drop` + `SIGTERM`/`SIGKILL` в `runner.rs`).
2. **Redaction-фильтр вывода:**
   - Добавь единый redactor в `runner.rs` (и в Python-раннере), который маскирует токены/пароли/ключи (`gho_...`, `sk-...`, `Bearer ...`, `HARNESS_OWNER_PASSWORD`) перед отправкой в UI или лог.
3. **Quote-Verified Memory для `harness/src/harness/memory_runtime.py`:**
   - Внедри проверку источника/цитаты при авто-сохранении фактов в память (если нет `source_ref` / цитаты — факт не записывается как verified).
4. **Permission-режимы в CLI и Desktop:**
   - Спроектируй явный переключатель режимов (`read-only / plan`, `ask-each-edit`, `auto-safe-edits`) в `execution-policy` и отображение текущего режима в шапке `harness-app`.

## Критерий готовности
- Аудит-отчёт + список исправлений в `docs/ports/security-audit.md`.
- Redaction-тесты в `cargo test` (`src-tauri/`) и quote-verified тест в `pytest`.
