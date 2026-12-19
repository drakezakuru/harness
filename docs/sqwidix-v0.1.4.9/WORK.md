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

- В работе.
