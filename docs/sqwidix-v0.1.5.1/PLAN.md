# Sqwidix v0.1.5.1 — Подробный план релиза (`PLAN.md`)

Внутренняя версия пакета: `0.1.51` (база: тег `v0.1.5.0` / коммит `e2f8550`, рабочая ветка `v0.1.5.1-work`).  
Базовый план: [sqwidix-v0.1.5.0/PLAN.md](../sqwidix-v0.1.5.0/PLAN.md)

## 1. Главный фокус

1. **Полностью закрыть перенесённый хвост из `v0.1.5.0`**: реальное подключение runtime/CLI-хелперов (без раздувания `loop.py`/`cli.py`), полная интеграция Desktop UX-компонентов и миграция всех legacy `.ss-*` → `.sx-*`.
2. **Внедрить clean-room возможности `v0.1.5.1+`**: усилить рой (`swarm`), `Persistent`-режим, безопасность, память, диагностику, MCP и автономное UX/UI-тестирование.

## 2. Обязательные инварианты

- **A20**: бюджет ограничивается ТОЛЬКО временем и шагами; токены/USD — никогда не жёсткий лимит.
- **Лицензии**: ядро `sqwidix` и `sqwidix-remote` — MIT/Apache-2.0/BSD (чистый stdlib в ядре); Desktop `harness-app` — AGPL-3.0-or-later.
- **Безопасность**: не ослаблять `FullAccessModal`, `PermissionCard`, `redact`, `sanitizeCardHtml`, `confirm.request`, CSP, `sandbox`, `contextBridge`. Секреты не попадают в логи, промпты, JSONL или renderer. Не трогать `harness/src/harness/distributed/*`, `tool_passport`, `skills_kb`, `S136-08`.
- **Размер монолитов**: не раздувать `loop.py` (4 447 строк) и `cli.py` (2 443 строки). Новая логика выносится в тонкие отдельные модули.
- **Классификация и контракты**: `PRODUCT_MODULES` в `harness/tests/_m_imports.py`, контракт минимального wheel (`test_minimal_cli_wheel.py` — в ядре нет файлов с префиксом `remote_`), `secret_scan.py` (тестовые токены дробить конкатенацией), тесты ядра импортируют `from sqwidix.*` (`rename_guard.py`), новые host-операции добавляются в `bridge-cases.json`.
- **Память (14 GiB RAM)**: локально запускать только затронутые тесты; все браузерные и Electron-тесты — строго с `--workers=1`.
- **Гейты перед коммитом каждой волны**: `npm run typecheck`, `npm run build` (если тронут `harness-app`), `python3 scripts/unwired_guard.py`, `python3 scripts/rename_guard.py`, `python3 -I scripts/secret_scan.py`, `./scripts/check-docs`.
- **Stop-points владельца**: НЕ публиковать релиз и НЕ сливать в `main` без явного подтверждения.

## 3. Волны реализации

- **W1** — Реальное подключение хелперов `v0.1.5.0` в runtime (`loop.py` / `children.py` / `cli_extras.py` через тонкие точки вызова): `secret_bridge`, `swarm_runtime`, `todo_merge`, `promise_guard`, `temporal`, `spawn_idempotency`, `proc_reaper`, `delivery_ledger`, `unchanged_skip`, `trace_capture`, `failure_intake`, `bugfix_spec`, `scoped_steering`, `hook_trust`, `work_profiles`, `delta_review`, `zone_merge`, `plan_gate`, `midflight_steer`, `worktree_gate`, `plugin_fallback` (`--standalone`), `manifest_lock`.
- **W2** — Полная интеграция Desktop UX из хвоста `v0.1.5.0`: `workProfiles.ts` в `Composer.tsx` + шорткат отправки `Enter` vs `Mod+Enter`, единый Model Picker (Favorites + Recent + Catalog + reasoning effort), режим/вкладка «Код-ревью», Command Center в правой панели, `CycleFeed` (addressable action blocks, `UiCardBlock`, акцент на решениях, `Rewind` шага, кликабельные `file:line` в `MarkdownView`), `LeftSidebar` (`Unread`, сворачиваемые `Pinned`/`Projects`, быстрый старт, bulk-действия), `attentionNotify.ts` с click-to-focus. Vitest + Electron e2e (`--workers=1`).
- **W3** — Полная миграция legacy `.ss-*` → `.sx-*` (`settings.css` + 16 TSX) и упрощение пустого/Home экрана Desktop. Прогон `studio-layout.spec.ts --workers=1` и `mockups-visual.spec.ts --workers=1`, проверка WCAG AA и focus-trap.
- **W4** — Новое ядро роя `v0.1.5.1`: `Mission Contract` (`mission.md` + `validation-contract.md`) и `failing-test-first`, dependency-ordered wave scheduler + DAG task lock-and-claim, scoped peer mailboxes (`0600`), session forking (CoW + worktree) и 2-candidate `Arena` worktree race (A20), stacked diffs и inline diff comment → `midflight_steer`.
- **W5** — Память, диагностика, провайдеры и MCP: tiered memory blocks + conflict-superseding fact chains + Knowledge Note proposals, `/handoff`, `Architect/Editor` split + LSP diagnostics adapter + opt-in Tree-sitter repo map (stdlib fallback), read-only `Librarian`, API key rotation pool + proxy-layer secret injection (`SecretScope`), MCP 2026 Elicitation (`confirm.request`) + stateless `resources/subscribe`, local OTel GenAI latency waterfall (`0600`, metadata-only).
- **W6** — Автономное UX/UI-тестирование и удалённые сценарии: isolated UI self-test subagent (`--workers=1`) + in-loop screenshot-diff, interactive terminal handover (`ctrl+t`), VPS env snapshot + SSH `Takeover` (fail-closed) + одноразовые `pair`-ссылки (TTL/одноразовый/отзыв), синхронный Adversary Mode + Idle-time очередь / Recipes, remote steering через Telegram (opt-in, allowlist, `0600`, без обхода `PermissionCard`).
- **D1** — Бамп `0.1.50` → `0.1.51`, `CHANGELOG.md`, `WORK.md`, `ACCEPTANCE-EVIDENCE.md`, `USER-GUIDE.md`, `PLAN-QUEUE.md`, `./scripts/check-docs --release-docs v0.1.5.1`, CI `Sqwidix Acceptance Gate` 5/5, аннотированный тег `v0.1.5.1`, Draft Release проверка (`sha256`, `cosign`, `cmp -s`).
