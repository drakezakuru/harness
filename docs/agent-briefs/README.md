# План разбора чужих харнессов и переноса лучших механик в Harness

Набор готовых ТЗ (brief-файлов) для ночных субагентов / `/teamwork` / `/goal`.
Каждый brief содержит точные источники, целевые файлы в нашем репо, конкретные задачи и критерии готовности с тестами.

## Карта агентов

| # | Файл | Фокус | Источники | Приоритет |
|---|---|---|---|---|
| 01 | [01-flecten-talker-worker-ide.md](01-flecten-talker-worker-ide.md) | Talker+Worker, AST+BM25 sniper search, shared read cache, откат shell-команд | `AnnenkovLabs/flecten` | P0 |
| 02 | [02-hermes-loop-sqlite-gateway.md](02-hermes-loop-sqlite-gateway.md) | Фазовый `conversation_loop`, 3-tier byte-stable prompt cache, SQLite WAL+FTS5, tool registry | `/home/deck/Desktop/reversea/hermes-reverse` | P0 |
| 03 | [03-antigravity-swarm-sidecars.md](03-antigravity-swarm-sidecars.md) | `native_swarm` доска + `swarm_monitor` сторож застоя + `swarm_narrator` Overview + cron sidecars | `/home/deck/Desktop/reversea/antigravity-re` | P1 |
| 04 | [04-claude-codex-hooks-skills.md](04-claude-codex-hooks-skills.md) | 4 базовых hook-события (`Z.A.E.B.A.L` hook), авто-`sha256` для индекса, `--target` для всех клиентов | `/home/deck/Desktop/reversea/REVERSES-2026-10-19` | P1 |
| 05 | [05-client-desktop-design-ux.md](05-client-desktop-design-ux.md) | **Клиент 1 (Desktop UI/UX & Дизайн):** 3-панельный layout, переключатель `Agent | IDE`, интерактивные HTML-карточки, Swarm Overview, дизайн-система | `flecten`, `antigravity-re`, `CLAUDE-DESKTOP` | P0 |
| 06 | [06-client-cli-tui-and-features.md](06-client-cli-tui-and-features.md) | **Клиент 2 (CLI / TUI & Функциональный паритет):** live-стриминг в TUI, ветки чата, вкладки Changes/History/Terminal/Worker, откат, горячие клавиши | `flecten`, `hermes-reverse`, `CODEX`, `CLAUDE` | P1 |
| 07 | [07-security-approvals-and-telemetry.md](07-security-approvals-and-telemetry.md) | **Безопасность, Approvals и Телеметрия:** stdin-токены, аудит Tauri Rust моста, гранулярные approvals, quote-verified память, бюджет/квоты | `antigravity-re`, `hermes-reverse`, `flecten`, `CLAUDE` | P1 |

## Рекомендуемый порядок запуска на ночь
1. Параллельно (wave 1): **01 + 02 + 05** (ядро скорости/поиска + кэш промпта + дизайн Desktop-клиента).
2. Параллельно (wave 2): **03 + 04 + 06 + 07** (рой/монитор + хуки/маркетплейс + CLI/TUI клиент + безопасность).
3. Финальный верификатор: прогон `pytest`, `vitest`, `cargo test` и сборка отчёта в `docs/ports/SUMMARY.md`.
