# Журнал работ Sqwidix v0.1.4.9 (внутр. `0.1.20`)

Ветка: `v0.1.4.0-work`. База: `e052ec8`.

## W1 — Производительность и модульность Desktop (`W049-01..04`)

- `W049-01`: `shell/CycleFeed.tsx` — `React.memo` для `FeedLine`, `StepGroupLine`, `SubagentRow`, `SubagentRowItem`; `useMemo` для `buildCycleFeedRows`/`stepRows`/`subagentRows`; стабильные ключи строк шагов; окно видимости `FEED_VISIBLE_WINDOW = 20` с кнопкой раскрытия ранних шагов (`Show earlier steps (+N)` / `Показать более ранние шаги (+N)`).
- `W049-02`: `components/StudioDiffViewer.tsx` — `React.memo` на `PatchBody`, сохранено 120-строчное окно `usePageWindow` (совместимо с `studio-diff-metadata.test.tsx`), добавлена кнопка «Показать всё / Свернуть к странице» и точный счётчик оставшихся строк (`+N`).
- `W049-03`: `shell/Composer.tsx` разбит на чистые подмодули без изменения поведения и CSS-классов:
  - `shell/ComposerMenus.tsx` (`SlashMenu`, `AtFileMenu`)
  - `shell/ComposerModelPopover.tsx` (`ComposerModelPopover`)
  - `shell/ComposerChips.tsx` (`ProjectPicker`, `AccessModeChip`, `DeadlineChip`, `MODE_ICON`)
- `W049-04`: закрыты устаревшие `TODO(merge)` в `settings/ui/controls.tsx` и `settings/ui/sx-tokens.css` (`renderer/styles/tokens.css` уже предоставляет все роли). `workspace.tsx` проверен — активно импортируется в `renderer/screens/index.tsx` (`useWorkspace`), оставлен.
- Проверки W1:
  - `npm run typecheck`: OK
  - `npm run build` + `verify-build.mjs`: OK (entry JS `163.63 kB`)
  - `python3 scripts/unwired_guard.py`: OK (211 modules, 172 reachable, 39 allowlisted, 0 errors)
  - `./scripts/check-docs`: OK (0 errors)
  - Vitest (9 файлов, 61 тест): `studio-shell`, `studio-diff-drafts`, `studio-diff-filter`, `studio-diff-metadata` (6/6), `cycle-tool-folding`, `cycle-subagents`, `cycle-presets`, `slash-commands`, `v0146-primitives` — все зелёные.

## W2 — Надёжность ядра и восстановление после сбоев (`W049-05..08`)

- `W049-05`: `cycle/connection.ts` — добавлены `reconnectBackoffMs` (ограниченный экспоненциальный backoff `1s → 2s → 4s → 8s → 15s`) и `CycleSeqDeduper` (дедупликация повторно доставленных событий по `seq`). `cycle/store.tsx` — интеграция дедупликации событий, опциональный `autoReconnect` (по умолчанию `false`, чтобы не ломать контракт одиночного автоповтора `S134-21`), гарантированный сброс таймеров, `launchInProgress`, `launchStreams`, `earlyStreamEnd` и `busy` при размонтировании/смене режима.
- `W049-06`: `harness/src/harness/session.py` — проверены все записи (все уже используют `atomic_write_bytes(..., mode=0o600)`), добавлен `fh.flush()` в `_append_jsonl`, добавлены `read_jsonl_diagnostics()` и `diagnose_session_journals()` для аккуратной диагностики повреждённых/оборванных строк без падения `resume`.
- `W049-07`: `harness/src/harness/children.py` — гарантированное освобождение слотов `_live` и фиксация причины завершения (`cycles_exhausted` / `stopped` / `crash`) внутри `_run_batch` при любом исключении, включая отказ `reserve_cycle` и сбои запуска потоков.
- `W049-08`: `harness/src/harness/loop.py` — безрисковых правок протокола не требовалось; основной файл оставлен нетронутым во избежание регрессий перед `0.1.5.0`.
- Проверки W2:
  - Vitest `tests/ui/connection-recovery.test.tsx`: 5/5 OK
  - pytest `tests/test_w049_reliability.py`: 4/4 OK; регрессия `test_stop_no_child_leak`, `test_max_children_per_batch`, `test_v0146_z2_children_events`, `test_v0145_z2_session_loop`: 50/50 OK
  - `npm run typecheck`, `npm run build`, `unwired_guard.py`, `check-docs`: OK (0 errors)

## W3 — Безопасный импорт пресетов (`presets.import --trust`) и IPC 5 (`W049-09..11`)

- В работе.
