# ACCEPTANCE-EVIDENCE — Sqwidix v0.1.4.8 (внутр. `0.1.19`)

Ветка: `v0.1.4.0-work`. Волны: W1 (`372ba91`), W2 (`2c4324f`), W3 (`5a74191`), W4 (`377796e`).

## Проверки (точечные, `--workers=1`, 14 GiB RAM)
- `npm run typecheck`: OK (0 errors).
- `npm run build` + `verify-build.mjs`: OK (644ms, relative renderer assets, entry JS < 320 kB, all JS < 500 kB, sandboxed main, contextBridge preload).
- `python3 scripts/unwired_guard.py`: OK (211 modules, 172 reachable from 16 entry points, 39 allowlisted, 0 errors).
- `./scripts/check-docs`: OK (0 errors).
- Vitest (затронутые):
  - `tests/ui/v0146-primitives.test.tsx`, `tests/ui/studio-unsent.test.tsx`, `tests/ui/design_ux.test.tsx`, `tests/ui/studio-shell.test.tsx`, `tests/ui/cycle-approval.test.tsx`, `tests/ui/studio-settings.test.tsx` (17/17), `tests/ui/phase2-native-settings.test.tsx` (2/2), `tests/ui/studio-inspectors.test.tsx` (18/18) — все зелёные.
- Playwright visual audit:
  - `npx playwright test --workers=1 e2e/mockups-visual.spec.ts` — **21/21 passed** (25.4s): 9 состояний × `dark`/`light` + узкие окна `360px`/`768px` (без горизонтального переполнения) + проверка отсутствия английских идентификаторов в русском UI настроек/редактора/пресетов.

## Ограничения
- IPC-контракт 4, протокол ядра и проверки безопасности (`FullAccessModal`, `PermissionCard`, `redact`, `sanitizeCardHtml`) не ослаблялись.
- Внешние CDN-шрифты и картинки не добавлялись.
- Полный прогон CI (acceptance/nightly/Electron e2e), тег `v0.1.4.8`, Draft Release и слияние в `main` — после подтверждения владельца.
