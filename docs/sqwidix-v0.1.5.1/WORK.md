# Sqwidix v0.1.5.1 — Журнал работ (`WORK.md`)

Ветка: `v0.1.5.1-work` (база: `v0.1.5.0` / `e2f8550`)  
Внутренняя версия пакета: `0.1.51`  
План: [PLAN.md](./PLAN.md)

## Статус волн

- [x] **W1** — Реальное подключение хелперов `v0.1.5.0` в runtime (`loop.py`/`children.py`/`cli_extras.py`) и CLI через `runtime_context.py`.
- [x] **W2** — Полная интеграция Desktop UX (`Composer`, Model Picker, Код-ревью, Command Center, `CycleFeed`, `LeftSidebar`, `attentionNotify`).
- [x] **W3** — Полная миграция legacy `.ss-*` → `.sx-*` (**0** `.ss-*` осталось).
- [x] **W4** — Новое ядро роя `v0.1.5.1` (`Mission Contract`, wave scheduler + DAG lock-and-claim, peer mailboxes `0600`, forking/Arena, stacked diffs/inline comments).
- [x] **W5** — Память, диагностика, провайдеры и MCP (`tiered memory`, `/handoff`, `Architect/Editor`, LSP/stdlib map, `Librarian`, key rotation, MCP 2026, OTel waterfall).
- [x] **W6** — Автономное UX/UI-тестирование и удалённые сценарии (UI self-test, `ctrl+t`, SSH `Takeover` + `pair`, Adversary/Idle queue, Telegram steering).
- [x] **D1** — Бамп `0.1.50` → `0.1.51`, `CHANGELOG.md`, `ACCEPTANCE-EVIDENCE.md`, `USER-GUIDE.md`, `check-docs --release-docs v0.1.5.1`, CI `Sqwidix Acceptance Gate` **5/5** (`50647869763`, `e6f3361`), аннотированный тег `v0.1.5.1`.

## Результаты проверок по волнам

### W1
- Добавлен `harness/src/harness/runtime_context.py` (единый тонкий координатор, `PRODUCT_MODULES` в `_m_imports.py`) — `loop.py` увеличен лишь на ~23 строки, `children.py` получил `_get_runtime()`, `_refresh_swarm_view()`, каскадный `cancel_spawn_tree`, `cli_extras.py` — `--work-profile` и `--standalone`.
- `pytest -q harness/tests/test_v0151_w1.py harness/tests/test_v0150_w1.py harness/tests/test_v0150_w2.py harness/tests/test_phase_m_architecture.py harness/tests/test_minimal_cli_wheel.py`: **33 passed (4.07s)**.
- `unwired_guard.py`: **OK** (235 modules, 203 reachable, 32 allowlisted, 0 errors).
- `rename_guard.py`: **OK** (445 files, no unreviewed identifiers).

### W2
- `Composer.tsx`: интегрирован переключатель профилей (`Flash`/`Cardinal`/`Persistent`/`Crash Test`, `localStorage`) и настраиваемый шорткат отправки `Enter` vs `Mod+Enter` через `shouldSendOnKeyDown`.
- `ComposerModelPopover.tsx`: единый Model Picker (`Favorites` + `Recent` + `Catalog` + индикатор `reasoningEffort`).
- `CodeReviewPanel.tsx`: срез (`uncommitted`/`last_commit`/`branch`), линзы (`correctness`/`security`/`tests`), кнопка «Fix selected» в 1 клик.
- `CycleRightPane.tsx`: подключён `attentionNotify.ts` (через `useEffect`, click-to-focus) и переключатель `CodeReviewPanel`.
- `CycleFeed.tsx`: кнопка `Rewind` на шагах с подтверждением.
- `LeftSidebar.tsx`: группа `Unread` с bulk `Mark all read`, сворачиваемые `Projects`/`Pinned`, кнопка быстрого старта `+`.
- `npm run typecheck`: **0 errors**.
- `vitest run tests/v0151-w2.test.tsx tests/v0150-w3.test.tsx`: **9 passed**.
- `npm run build` + `verify-build.mjs`: **OK** (entry JS 171.01 kB < 320 kB).
