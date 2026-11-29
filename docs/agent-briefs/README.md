# План разбора чужих харнессов и переноса лучших механик в Harness

Набор готовых ТЗ (brief-файлов) для ночных субагентов / `/teamwork` / `/goal`.

## Строгий порядок волн

### Wave 1 — Разбор и перенос ядра чужих харнессов (сначала ядро!)
1. [01-flecten-talker-worker-ide.md](01-flecten-talker-worker-ide.md) — Talker+Worker, AST+BM25 sniper search, shared read cache, откат shell-команд (`AnnenkovLabs/flecten`)
2. [02-hermes-loop-sqlite-gateway.md](02-hermes-loop-sqlite-gateway.md) — Фазовый `conversation_loop`, 3-tier byte-stable prompt cache, SQLite WAL+FTS5, tool registry (`hermes-reverse`)
3. [03-antigravity-swarm-sidecars.md](03-antigravity-swarm-sidecars.md) — `native_swarm` доска + `swarm_monitor` сторож застоя + `swarm_narrator` Overview + cron sidecars (`antigravity-re`)
4. [04-claude-codex-hooks-skills.md](04-claude-codex-hooks-skills.md) — 4 базовых hook-события (`Z.A.E.B.A.L` hook), авто-`sha256` для индекса, `--target` для всех клиентов (`REVERSES-2026-10-19`)
5. [07-security-approvals-and-telemetry.md](07-security-approvals-and-telemetry.md) — Безопасность Tauri Rust моста, redactor секретов, quote-verified память, permission-режимы

### Wave 2 — Доп. разведка других харнессов (перед заморозкой API)
6. [08-extra-harnesses-gap-scan.md](08-extra-harnesses-gap-scan.md) — Поиск недостающих фич у других харнессов (OpenCode, Cline/Roo, Zed ACP, MCP Apps, checkpoints) и добор в ядро до старта клиентов.

### Wave 3 — Клиенты (ТОЛЬКО В САМОМ КОНЦЕ, поверх готового ядра!)
7. [05-client-desktop-design-ux.md](05-client-desktop-design-ux.md) — **Клиент 1 (Desktop Tauri v2 + React 19):** дизайн-система, переключатель `Agent | IDE`, интерактивные HTML-карточки, Swarm Overview
8. [06-client-cli-tui-and-features.md](06-client-cli-tui-and-features.md) — **Клиент 2 (CLI / TUI):** матрица паритета, ветки чата, словарь терминов проекта, slash-команды в `chat_repl.py`
