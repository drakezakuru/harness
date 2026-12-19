# Work Log — Sqwidix v0.1.4.6

Внутренняя версия: `0.1.17`.

## Выполнено и проверено (2026-12-19)

- **W046-08 / W046-12 (`CyclePanel` → `CycleRightPane`):**
  - Из [CyclePanel.tsx](../../harness-app/src/renderer/cycle/components/CyclePanel.tsx) убраны `EngineBadge`, `GlobalCycleRail`, `StatusCard`, `ContextXray`, `FindingsCard` и `RewindTimeline`; в доке остались только `CycleConnectionNotice`, `FollowupBanner`, кнопка повтора статуса и ошибки.
  - Выделен `CycleInspectorPanel`, подключённый во вкладке `cycle-status` в [CycleRightPane.tsx](../../harness-app/src/renderer/shell/CycleRightPane.tsx) (кнопка открытия в заголовке панели, пункт «Детали цикла» в меню задачи и переключение через кнопку правой панели).
  - Сверены скриншоты `empty-dark.png`, `running-dark.png`, `approve-dark.png`.
- **W046-16 и тесты:**
  - `npm run typecheck` — OK.
  - Затронутые Vitest (8 файлов, 34/34) — OK.
  - Playwright e2e (14 файлов + `mockups-visual`, `--workers=1`, 48/48) — OK.
  - `npm run build` и `verify-build.mjs` — OK.
  - `unwired_guard.py`, `rename_guard.py`, `secret_scan.py`, `./scripts/check-docs` — OK (0 ошибок).
  - Electron e2e: **4/4** (`cycle-real-sidecar.spec.ts` 2/2 — полный проход с реальным sidecar, `plan_write`, `revise`, `approve`, `question`, `permission`, `rollback`, `export`, `diagnostics`, `resume`, `fallback`, субагенты и 7 HTTP-ошибок; `first-five-minutes.spec.ts` 14/14; upgrade v0.0.3).
- **Пойманные реальные баги (исправлены):**
  - [PermissionCard.tsx](../../harness-app/src/renderer/cycle/components/PermissionCard.tsx): `describeRequest` скрывал имя файла, если sidecar передавал непустой `reason` (например, `"режим careful"`). Теперь имя файла всегда показывается.
  - [chat.css](../../harness-app/src/renderer/styles/chat.css): у `.hc-dock` не было `position: relative; z-index: 2` и стоял `overflow: auto`, из-за чего меню режимов доступа, раскрывающееся вверх, перекрывалось `.hc-cycle-scroll`.
- **D1 версия:** обновлена с `0.1.16` до `0.1.17` в `harness-app/package.json`, `harness/pyproject.toml`, `harness/src/harness/__init__.py`, `harness-remote/pyproject.toml`, `harness-remote/src/harness_remote/__init__.py`; добавлена секция `## v0.1.4.6` в `CHANGELOG.md`.

## Осталось до релиза

- Закоммитить, запушить, прогнать CI (`acceptance.yml` / `nightly.yml`), оформить `ACCEPTANCE-EVIDENCE.md`, тег `v0.1.4.6` и Draft-релиз.
