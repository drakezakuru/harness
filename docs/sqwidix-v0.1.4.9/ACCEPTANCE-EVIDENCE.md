# Acceptance Evidence — Sqwidix v0.1.4.9 (внутр. `0.1.20`)

Ветка: `v0.1.4.0-work`.  
Коммиты волн:
- W1 (`05943a9`): мемоизация `CycleFeed`/`StudioDiffViewer`, окно последних 20 шагов, разбиение `Composer.tsx` на `ComposerMenus`/`ComposerModelPopover`/`ComposerChips`, закрытие `TODO(merge)`.
- W2 (`44fbf2e`): `reconnectBackoffMs` + `CycleSeqDeduper`, очистка таймеров/`busy`, `read_jsonl_diagnostics`/`diagnose_session_journals`, гарантированное освобождение слотов `children.py`.
- W3 (`ecdc606`): IPC 5 `presets.import` (`preset.chooseArchive` + `confirm.request` + проверки расширения/размера/симлинков), `ImportPresetDialog.tsx`, тесты безопасности `bridge-presets-import.test.ts`.
- W4 (`a3fe33f`): ревизия `unwired-allowlist.json` (39 записей: 15 `distributed*`, 15 серверных/внешних, 9 кандидатов на `0.1.5.0`) и `BACKLOG.md` (остаётся только `S136-08`).

## Локальные проверки (машинные результаты)

- `npm run typecheck`: OK (exit 0)
- `npm run build` + `verify-build.mjs`: OK (entry JS ~`163.5 kB`, lazy `ImportPresetDialog` `3.95 kB`)
- `python3 scripts/unwired_guard.py`: OK (211 modules, 172 reachable, 39 allowlisted, 0 errors)
- `./scripts/check-docs`: OK (0 errors)
- Vitest (точечно): W1 9 файлов (61/61 после фикса окна `StudioDiffViewer`), W2 `connection-recovery` 5/5, W3 4 файла (`bridge-presets-import`, `bridge-presets-subagents`, `presets-store`, `contract`) 26/26
- pytest (точечно): `test_w049_reliability.py` 4/4, регрессия `children`/`session` 50/50
- Playwright `e2e/mockups-visual.spec.ts --workers=1`: **21/21 PASS (`25.4s`)**
- Electron e2e (`playwright.electron.config.ts --workers=1`): живой цикл с пресетами/субагентами/правами/диффом (14/14 шагов) PASS (`12.0s`), `v0.0.3` userData reopen PASS (`2.8s`).

## CI (GitHub Actions)
- `Sqwidix Acceptance Gate` (`50609731537`, коммит `cf6667b`): **5/5 success** (`desktop-renderer`, `desktop-native`, `server-and-pg`, `docs-and-guards`, `core-and-wheels`).
  - Исправлен предсуществующий дрифт селекторов в `cycle-real-sidecar.spec.ts`, `studio-layout.spec.ts`, `studio-quality-shift.spec.ts` и др.

## Ограничения
- Draft Release собирается через `release-desktop.yml`; публикация не выполнялась.
- `S136-08` остаётся отложенным; 9 кандидатов в `scripts/unwired-allowlist.json` отложены до `v0.1.5.0`.
