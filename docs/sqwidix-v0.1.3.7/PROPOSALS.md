# Предложения 0.1.3.7 — Qwen Code и Kilo Code

**База разбора: 2f3ccc2 (v0.1.3-work).**

Правила серии: код берём только MIT / Apache-2.0 / BSD и только как предложение; GPL/AGPL — лишь UX. A20: никаких лимитов по токенам в промптах и проверках — ограничивают время и шаги. Живых прогонов не было. Принятие/отклонение — решение владельца, здесь только `take` / `skip` / `ours-better`.

Источники: `qwen-code@38e7794b` (Apache-2.0), `kilocode@648e1936` (MIT), `наш` — код на базе `2f3ccc2`. Стиль атрибуции — как в `docs/harness/ИСТОЧНИКИ-ИДЕЙ.md`: источник + путь, чтобы через месяц было видно происхождение.

## Таблица

| id | область | изменение | риск | лицензия | источник | рекомендация |
|---|---|---|---|---|---|---|
| S137-01 | цель | Goal-режим: `/goal` с objective, независимый verifier по транскрипту, no-progress 3, остановка только по времени/шагам (без токенов) | medium | Apache-2.0 | qwen-code `packages/core/src/goals/goal-runtime.ts`, `docs/users/features/goals.md` | take |
| S137-02 | цель | Verifier требует свежее tool-доказательство (цитата вывода/exit code); нет доказательства → «not yet», цикл продолжается | medium | Apache-2.0 | qwen-code `packages/core/src/goals/goal-verifier.ts` | take |
| S137-03 | цель | Пауза всегда с причиной: interrupted / verifier_failed / no_progress / limit — в отчёте, `stop_reason` и TUI | low | Apache-2.0 | qwen-code `packages/core/src/goals/goal-protocol.ts` (pause reasons) | take |
| S137-04 | идеи | Подключить `ideas.py` как read-only goal-draft: карточки цели с checks, owner-gate перед запуском (сейчас модуль мёртвый) | low | Apache-2.0 | qwen-code `/goal-draft` + `наш harness/src/harness/ideas.py` | take |
| S137-05 | сравнение моделей | `sqwidix compare` (Arena-lite): N прогонов одной задачи разными моделями в изолированных workdir, сводка, ручной выбор победителя; без нового TUI | medium | Apache-2.0 | qwen-code `packages/core/src/agents/arena/ArenaManager.ts`, `docs/users/features/arena.md` | take |
| S137-06 | сравнение моделей | Сводка diff по файлам (additions/deletions) и метрики на прогон (шаги, время, tool calls) в отчёте compare | low | Apache-2.0 | qwen-code `agents/arena/diff-summary.ts` | take |
| S137-07 | субагенты | Общая доска `board_post`/`board_read` для детей без wake/назначения | low | MIT | kilocode `docs/automate/agent-manager.md` (Kilo Swarm) | skip — наши дети батчевые, отчёты приходят через `wait_children`; доска без wake не даёт выигрыша |
| S137-08 | субагенты | `task_id`-возобновление упавшего/прерванного ребёнка | medium | MIT | kilocode `docs/customize/custom-subagents.md` | skip — у нас resume на уровне сессии (`run --resume`), ребёнка перезапускает родитель |
| S137-09 | субагенты | Plan-before-act: ребёнок сдаёт план, лидер одобряет (`team_plan_approval`) | medium | Apache-2.0 | qwen-code `packages/core/src/tools/team-plan-approval.ts` | skip — нет интерактивного лидера; наш spawn батчевый |
| S137-10 | субагенты | Файловая почта между детьми (mutex + proper-lockfile + atomic write) | medium | Apache-2.0 | qwen-code `packages/core/src/agents/team/mailbox.ts` | skip — `wait_children` достаточно; почта тянет конкурентность и новые состояния |
| S137-11 | маркетплейс | Несколько источников реестра: `skills sources add/list/remove` (совместимо с Claude-форматом) | low | Apache-2.0 | qwen-code `packages/cli/src/commands/extensions/sources.ts` | take |
| S137-12 | маркетплейс | Строгая проверка tar-архива скилла для мультифайловых скиллов: один корень, без symlink/hardlink/traversal, `name` = id, YAML без eval | low | MIT | kilocode `packages/opencode/src/kilocode/marketplace/skill-archive.ts` | take |
| S137-13 | маркетплейс | `--scope project|global` и печать назначения до записи | low | MIT | kilocode `packages/kilo-docs/pages/customize/marketplace.md` | take |
| S137-14 | маркетплейс | Companion skills у MCP-сервера с receipts владения и удалением вместе с MCP | medium | MIT | kilocode `marketplace/companions.ts` | skip — у нас нет своего каталога MCP; MCP клиентский |
| S137-15 | маркетплейс | Обязательный sha256 + https-only + pin IP + запрет cross-origin — сохранить как преимущество | low | — | наш `harness/src/harness/skills_marketplace.py` | ours-better |
| S137-16 | права | Path-glob правила allow/ask/deny с last-match-wins для read/write внутри workspace | medium | MIT | kilocode `docs/customize/agent-permissions.md` | take |
| S137-17 | права | `.env`/`*.env.*` спрашивать всегда, `.env.example` разрешать | low | MIT | kilocode `docs/getting-started/settings/auto-approving-actions.md` | ours-better — `secret_paths` уже даёт жёсткий пол |
| S137-18 | права | `doom_loop`: при повторяющемся падении спрашивать владельца, а не останавливаться | low | MIT | kilocode `packages/opencode/src/session/processor.ts:528` | skip — контракт: ошибка → стоп и доклад; вопрос посреди цикла размывает это правило |
| S137-19 | режимы | Plan-файл как единственная разрешённая запись в plan/read-only режиме | low | MIT | kilocode `packages/opencode/src/kilocode/plan-file.ts` | take |
| S137-20 | контекст | Загрузка проектных инструкций (`AGENTS.md`, `.harness/rules/*.md`) с приоритетом project > user и redaction | low | MIT | kilocode `docs/customize/custom-rules.md`, `rules-migrator.ts` | take |
| S137-21 | промпт | Модель-специфичные примеры вызова инструмента + фильтр по объявленным действиям | low | Apache-2.0 | qwen-code `packages/core/src/core/prompts.ts:1337-1400` | skip — у нас один JSON-формат действия, примеры не нужны |
| S137-22 | промпт | Per-turn cap на число tool calls (`model.maxToolCallsPerTurn`) | low | Apache-2.0 | qwen-code `packages/core/src/services/turn-tool-call-cap.ts` | skip — шаги уже ограничивают; новый лимит не нужен (A20 — не плодить ограничения) |
| S137-23 | лимиты | Token-budget 30M по умолчанию у автономной цели | high | Apache-2.0 | qwen-code `packages/core/src/goals/goal-protocol.ts:44` | skip — прямо противоречит A20 |
| S137-24 | лимиты | Verifier-окно 256000 байт / 8000 на запись | medium | Apache-2.0 | qwen-code `docs/users/features/goals.md` | skip — A20: не резать доказательства по объёму; ограничивать время/шаги |
| S137-25 | сессии/файлы | Checkpoints-снапшоты с revert по сообщению | medium | MIT | kilocode `packages/kilo-docs/pages/code-with-ai/features/checkpoints.md` | ours-better — `rollback.py` (three-way diff, conflict-safe) точнее отката всего сообщения |
| S137-26 | сессии | Agent Manager: панель параллельных worktree-сессий | high | MIT | kilocode `docs/automate/agent-manager.md` | skip — CLI-first; worktree уже есть у детей и в distributed |
| S137-27 | CLI | Скрыть/сгруппировать внутренние команды в `--help` (cycle, sidecar, parity, desktop-*, execution-policy, diagnostics) | low | — | наш `shots/ours-help.txt` (23 команды, 13 инфраструктурных) | take |
| S137-28 | CLI | `/loop` как cron-планировщик промптов в живой сессии | medium | Apache-2.0 | qwen-code `docs/users/features/scheduled-tasks.md` | skip — наши задачи одноразовые, системный cron закрывает сценарий |
| S137-29 | интеграции | Chat-каналы (Telegram/Feishu/DingTalk/WeChat/…) как поверхности | high | Apache-2.0 | qwen-code `packages/channels/` | skip — у нас только `[notify]` Telegram; каналы — отдельный продукт |
| S137-30 | телеметрия | Opt-out телеметрии с приоритетами по клиентам | low | MIT | kilocode `docs/getting-started/settings/product-telemetry.md` | ours-better — телеметрии нет вовсе |
| S137-31 | безопасность | Workspace trust gate для автономных режимов (goal/spawn/auto) | low | Apache-2.0 | qwen-code `docs/users/features/approval-mode.md:127`, `goalCommand.ts` (trusted folder) | take |
| S137-32 | расширяемость | Каталог плагинов (hooks/tools/providers) как в extension-системе | high | Apache-2.0 | qwen-code `packages/core/src/extension/` | skip — нет plugin API; сначала стабилизировать ядро |

Итого: **32 предложения** — `take` 14, `skip` 14, `ours-better` 4.

## Комментарии по группам

**Цель (S137-01…04).** Самая ценная находка слота. Наш `anti_lazy.py` — это контракт в промпте; Qwen сделал из того же тезиса **исполняемый** механизм: независимый verifier читает транскрипт и отклоняет «готово» без свежего доказательства, а no-progress 3 не даёт крутиться вхолостую. Берём механику, но без token-budget (A20) и без байтового окна доказательств: ограничение — время и шаги. `ideas.py` при этом перестаёт быть мёртвым кодом и становится goal-draft'ом.

**Сравнение моделей (S137-05…06).** Полный Arena (5 моделей, вкладки, PTY, выбор победителя) нам не нужен: это TUI-продукт. Нужен дешёвый `compare`: те же `run`-прогоны в отдельных workdir, сводка diff/метрик, выбор вручную. Работает поверх уже существующих `run --json`, `review`, `worktree`-флага детей.

**Субагенты (S137-07…10).** Все четыре — skip. Наша модель «spawn → wait_children → отчёты» проще и безопаснее; почта, план-одобрение и доска с wake требуют интерактивного лидера, которого у нас нет. Это не «плохо у них» — это другой продукт.

**Маркетплейс (S137-11…15).** У нас уже есть строже целостность (sha256), но уже функциональность (один файл, один индекс, без scope). Берём три дешёвых улучшения: несколько источников, строгая tar-валидация на будущее (мультифайловые скиллы), scope project/global. Companion skills и receipts — skip: у нас нет каталога MCP. Кросс-харнесс-targets (`claude/codex/antigravity/hermes`) — отдельный вопрос владельцу (см. `REMAINING.md`).

**Права и режимы (S137-16…19).** Path-glob правила — реальный пробел: сейчас careful-режим спрашивает всё, ultra — разрешает рутину, а «разрешить `docs/*`, спрашивать остальное» сказать нечем. Plan-файл как единственная запись в plan-режиме — дешёвый и понятный инвариант. `doom_loop` не берём: наш контракт «стоп и доклад» лучше вопроса посреди цикла. `.env` — уже лучше.

**Контекст и промпт (S137-20…22).** Проектные инструкции мы не читаем вообще — это пробел (Kilo и Qwen читают). Модельные примеры и per-turn cap — skip: у нас другой протокол (один JSON-экшен).

**Лимиты (S137-23…24).** Оба skip по A20. Это важная фиксация: Qwen по умолчанию вешает 30M-токеновое окно на автономную цель — ровно то, что владелец запретил.

**Сессии, CLI, каналы, телеметрия (S137-25…32).** Откат у нас точнее, телеметрии нет — фиксируем как преимущество. Agent Manager, `/loop`, каналы, плагины — skip как продуктовые поверхности другого класса. Скрытие внутренних команд в help — дешёвая гигиена. Workspace trust — берём: автономные режимы в незнакомой папке должны требовать явного доверия.
