# Sqwidix v0.1.5.0 — Журнал работ (`WORK.md`)

Ветка: `v0.1.5.0-work` (база: `18a7ba7`)  
Внутренняя версия пакета: `0.1.50`  
План: [PLAN.md](./PLAN.md)

## Статус волн

- [x] **W1** — Чистка allowlist (`sqlite_store`, `tool_registry`, `role_router` удалены), подключены `secret_manager` (`secret_bridge.py`) и `swarm_monitor` (`swarm_runtime.py`: `0600` + `O_NOFOLLOW` + `fsync`, разделение `hung` ≠ `timeout`), тонкие stdlib-хелперы через `swarm_helpers.py` (`todo_merge`, `promise_guard`, `temporal`, `spawn_idempotency`, `proc_reaper`, `delivery_ledger`, `unchanged_skip`, `trace_capture`, `failure_intake`, `bugfix_spec`, `scoped_steering`, `hook_trust`). `loop.py` не увеличен (`4447` строк).
- [x] **W2** — `harness_remote.remote_mode` (fail-closed, `SecretScope`, outbound allowlist, `.env` proxy/TLS filter, timeout+abort, подключён через `remote_host.py`), профили работы (`work_profiles.py`), фоновый Reviewer / Diff Critic (`delta_review.py` + failure taxonomy), `zone_merge.py` (`blocked_secret` + `protected_confirmed` + fail-closed `owned_paths` с двусторонней проверкой перекрытий), `plan_gate.py`, `midflight_steer.py`, `worktree_gate.py`, `trajectory_inspector.py`, `edit_memory.py`, `plugin_fallback.py`, `manifest_lock.py`.
- [x] **W3** — `harness.ui_cards` подключён (`ui_cards_bridge.py` + `uiCardSchema.ts` + `UiCardBlock.tsx` + `sanitizeCardHtml`, убран из allowlist — 7/7!), `CycleFeed` (свёрнутый прогресс шагов `Completed N steps · M files changed`), `workProfiles.ts` (`Flash`/`Cardinal`/`Persistent`/`Crash Test` + `Enter` vs `Mod+Enter`), `SwarmMonitorCard.tsx` (статус воркеров, замечания Reviewer с тегами, Overview A20, `Follow agent` с автопаузой при колесе/действии), `CycleRightPane` (full-width toggle + `SwarmMonitorCard`), `LeftSidebar` (`Running`/`Pinned`/`Recent`), `attentionNotify.ts` (attention-transition OS уведомления + `crash_recovery`), `fileLinks.ts` (безопасные ссылки `file:line`).
- [x] **W4** — Прогон `studio-layout.spec.ts --workers=1` (**18/18 passed**) и `mockups-visual.spec.ts --workers=1` (**21/21 passed**), `320×568`/`360×640`/`800×600`/`1280×800`, EN/RU, светлая/тёмная темы, 18px. (Полная миграция оставшихся 149 селекторов `.ss-*` в `settings.css` и 16 TSX-файлах вынесена в отдельный безопасный проход во избежание регрессии.)
- [x] **W5** — `scripts/check-docs` расширен на авто-обнаружение `docs/sqwidix-v0.1.4.6+` и pre-tag проверку `--release-docs vX.Y.Z` (`ACCEPTANCE-EVIDENCE.md` + `USER-GUIDE.md`); статусы `0.1.4.6`–`0.1.4.8` в `docs/PLAN-QUEUE.md` актуализированы (`done`, вошло в `v0.1.4.9`).
- [x] **D1 (до тега)** — Бамп `0.1.20` → `0.1.50`, `CHANGELOG.md`, `ACCEPTANCE-EVIDENCE.md`, `USER-GUIDE.md`, CI `Sqwidix Acceptance Gate` **5/5**, аннотированный тег `v0.1.5.0`, Draft Release и независимая проверка вложений.

## Результаты проверок по волнам

### W1
- `pytest -q harness/tests/test_v0150_w1.py harness/tests/test_hermes_port.py`: **13 passed**.
- `python3 scripts/unwired_guard.py`: **OK** (223 модуля, 189 reachable, 34 allowlisted — убрано 5 из 7 запланированных в W1; `remote_mode` в W2, `ui_cards` в W3).
- `python3 scripts/rename_guard.py`: **OK** (исправлены относительные импорты в `secret_bridge.py` и `swarm_runtime.py`).
- `./scripts/check-docs`: **OK**.

### W2
- `pytest -q harness/tests/test_v0150_w2.py`: **5 passed**.
- `python3 scripts/unwired_guard.py`: **OK** (233 модуля, 200 reachable, 33 allowlisted — `harness_remote.remote_mode` убран из allowlist).
- `python3 scripts/rename_guard.py`: **OK**.
- `./scripts/check-docs`: **OK**.

### W3
- `vitest run tests/v0150-w3.test.tsx`: **5 passed** (включая XSS/script/svg/iframe/url санитайзер `ui_cards` и невалидную схему).
- `npm run typecheck`: **0 errors** (исправлен `noUncheckedIndexedAccess` в `fileLinks.ts`).
- `npm run build` + `verify-build.mjs`: **OK** (entry JS 164.86 kB < 320 kB, sandboxed main, contextBridge preload).
- `python3 scripts/unwired_guard.py`: **OK** (234 модуля, 202 reachable, 32 allowlisted — все **7/7** запланированных записей удалены/подключены).
- `python3 scripts/rename_guard.py`: **OK**.

### W4 & W5
- `playwright test e2e/studio-layout.spec.ts --workers=1`: **18 passed (41.9s)**.
- `playwright test e2e/mockups-visual.spec.ts --workers=1`: **21 passed (26.1s)**.
- `./scripts/check-docs --release-docs v0.1.5.0`: **OK** (0 errors по `v0.0.2`–`v0.1.5.0`).

### Остаток, перенесённый за пределы 0.1.5.0
См. раздел «Не выполнено» в ACCEPTANCE-EVIDENCE.md (W4 миграция `.ss-*`, часть W3 UI, интеграция хелперов в `loop.py`).
