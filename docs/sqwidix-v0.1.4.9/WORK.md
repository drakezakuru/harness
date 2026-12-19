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

- `W049-09`: расширен контракт до **IPC 5** (без ломки `contract.version = 2`):
  - `shared/contract.ts`: добавлена строгая проверка параметра типа `boolean`.
  - `shared/bridge-contract.json`: добавлена операция `presets.import` (`transport: host`, `mutation: true`, `confirmation: native`, `params: ["archiveId"]`, `optionalParams: ["presetImportTrust"]`).
  - `shared/ipc.ts`: добавлен RPC `preset.chooseArchive` (не принимает путь из renderer).
  - `shared/presets.ts`: `MAX_PRESET_ARCHIVE_BYTES = 20 MiB`, `PRESET_ARCHIVE_EXT_RE`, типы `PresetArchiveChoice`/`PresetImportResult`.
  - `main/bridge.ts` + `main/core-catalog.ts` + `main/index.ts`: нативный выбор файла через `dialog.showOpenDialog` с проверками расширения (`.tar.gz`/`.tgz`/`.tar`), обычного файла (без симлинков/директорий), размера (`1..20 MiB`), одноразовым токеном `archiveId` (без передачи абсолютного пути в renderer) и обязательным `confirm.request`.
- `W049-10`: добавлен ленивый диалог `presets/ImportPresetDialog.tsx` (чанк `3.95 kB`) с предпросмотром имени/размера, предупреждением о `--trust` (по умолчанию read-only), напоминанием `refs_only` (ключи не импортируются) и кнопкой `Import…` / `Импорт…` в `settings/PresetsSection.tsx`.
- `W049-11`: добавлен набор тестов безопасности и контракта `tests/bridge-presets-import.test.ts` (отказ на прямые пути/path traversal/лишние поля, расширение, пустой файл, симлинк, отказ без `confirmationId`, проверка текста подтверждения).
- Проверки W3:
  - `npm run typecheck`, `npm run build`, `unwired_guard.py`, `check-docs`: OK (0 errors)
  - Vitest `bridge-presets-import`, `bridge-presets-subagents`, `presets-store`, `contract`: 26/26 OK
  - Electron e2e (`playwright.electron.config.ts --workers=1`): живой сквозной цикл с пресетами/субагентами/правами/диффом (14/14 шагов) — PASS (`12.0s`), переоткрытие `v0.0.3` userData — PASS (`2.8s`). 2 теста в `cycle-real-sidecar.spec.ts` упали на старом селекторе `tab "Models"` (в `v0.1.4.8` вкладка переименована в `"Models & keys"` — предсуществующий дрифт селектора, не связанный с W3).

## W4 — Ревизия хвостов и подготовка к `0.1.5.0` (`W049-12..14`)

- `W049-12`: ревизия `scripts/unwired-allowlist.json` (**39** записей):
  - **15** `harness.distributed*` (`wire_by: "0.1.x"`): запускаются через `python -m harness.distributed`.
  - **15** серверных/внешних (`wire_by: null`): `check_presets`, `live_provider`, `minimal`, `offline_worker`, `oss_manifest`, `persistent_worker`, `rust_profile`, `self_dev`, `steer`, `worker_adapter`, `self_install_worker`, `server_children`, `server_model`, `server_runtime`, `server_tools`.
  - **9** кандидатов на подключение или удаление в `0.1.5.0`: `harness.role_router`, `harness.secret_manager`, `harness.skills_kb`, `harness.sqlite_store`, `harness.swarm_monitor`, `harness.tool_passport`, `harness.tool_registry`, `harness.ui_cards`, `harness_remote.remote_mode`.
- `W049-13`: ревизия `docs/sqwidix-deferred/BACKLOG.md` (машинно-генерируемый файл, вручную не правился): из 28 отложенных пунктов 27 уже закрыты в `v0.1.4.0.1`–`v0.1.4.0.6`, остался только `S136-08` (SWE-bench-адаптер — включается только по явному запросу владельца).
- `W049-14`: визуальный и регрессионный прогон `e2e/mockups-visual.spec.ts --workers=1` — **21/21 PASS (`25.4s`)**, включая dark/light, `360px`/`768px`, `FullAccessModal`, `PermissionCard`, `DecisionCard`, `subagents`, `editor`, `preset` и проверку RU-локали.

## D1 — Бамп `0.1.20`, документация и push

- Бамп внутренней версии `0.1.19` → `0.1.20` в `harness-app/package.json`, `harness/pyproject.toml`, `harness/src/harness/__init__.py`, `harness-remote/pyproject.toml`, `harness-remote/src/harness_remote/__init__.py`.
- Обновлены `CHANGELOG.md`, `docs/PLAN-QUEUE.md`, добавлен `docs/sqwidix-v0.1.4.9/ACCEPTANCE-EVIDENCE.md`.
- Финальные гейты: `npm run typecheck`, `npm run build`, `python3 scripts/unwired_guard.py`, `./scripts/check-docs` — OK.
- Тег `v0.1.4.9`, публикация релиза и слияние в `main` НЕ выполнялись (ожидают подтверждения владельца).
