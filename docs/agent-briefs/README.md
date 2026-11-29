# План разбора чужих харнессов и переноса лучших механик в Harness

Набор готовых ТЗ (brief-файлов) для ночных субагентов / `/teamwork` / `/goal`.

## Порядок запуска

| Файл | Источник | Что забираем | Приоритет |
|---|---|---|---|
| [01-flecten-talker-worker-ide.md](01-flecten-talker-worker-ide.md) | `AnnenkovLabs/flecten` | Talker+Worker (мгновенный ответ пока воркер кодит), AST+BM25 sniper search, интерактивные HTML-карточки в чате, quote-verified память, откат shell-команд | P0 |
| [02-hermes-loop-sqlite-gateway.md](02-hermes-loop-sqlite-gateway.md) | `/home/deck/Desktop/reversea/hermes-reverse` | Фазовый `conversation_loop`, нормализация 3 протоколов, byte-stable 3-tier кэш промпта, SQLite WAL+FTS5, декларативная регистрация тулов | P0 |
| [03-antigravity-swarm-sidecars.md](03-antigravity-swarm-sidecars.md) | `/home/deck/Desktop/reversea/antigravity-re` | `native_swarm` (доска сообщений + `swarm_monitor` + `swarm_narrator`), cron sidecars, передача токенов через stdin вместо argv | P1 |
| [04-claude-codex-hooks-skills.md](04-claude-codex-hooks-skills.md) | `/home/deck/Desktop/reversea/REVERSES-2026-10-19` | 33 hook-события (`PreToolUse`/`PostToolUse`/`UserPromptSubmit` для `Z.A.E.B.A.L`), кросс-харнессный `SKILL.md` + экспорт в маркетплейс | P1 |
