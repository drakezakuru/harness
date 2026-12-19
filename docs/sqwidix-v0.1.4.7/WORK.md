# WORK — Sqwidix v0.1.4.7 (внутр. `0.1.18`)

Ветка: `v0.1.4.0-work`.

## W1 — Ядро, аудит лимитов и `todo.updated`

- **W047-01** (`children.py`, `config.py`, `loop.py`, `cli.py`): добавлен `SubagentsConfig` (`[subagents] max_parallel`, `max_spawns_per_call`, `max_live`) с валидацией диапазонов (`1..32`, `1..64`, `1..100`) и пробросом в `ChildManager`. Константы модуля сохранены как дефолты. Сообщения об отказе явно называют ключ конфигурации.
- **W047-02** (`limits.py`, `config.py`, `loop.py`): добавлены `no_progress_read_only_steps` (`None` → `max(no_progress_steps * 2, 16)` в фазе `plan`/`read_only`) и `repeated_actions_read_only` (`None` → прежнее `repeated_actions`), хелперы `effective_no_progress_steps` и `effective_repeated_actions`, и мягкое предупреждение `SYSTEM-REMINDER` за 2 шага до стопа по стагнации.
- **W047-03** (`children.py`): `max_depth` уже настраивался через `[limits].max_depth`; сообщения об отказе теперь явно подсказывают `[limits].max_depth`.
- **W047-04** (`loop.py`): в `--non-interactive` для отказов пола безопасности отслеживается `self._last_denied_key`; в журнал `floor_denied` добавлено поле `same_action: bool`, а в наблюдение — пояснение «повтор того же заблокированного действия» / «другое заблокированное действие» (с сохранением префикса `denied: `).
- **W047-05** (`subagent_registry.py`, `modes.py`): аудит `BUILTIN_CORE_TOOLS` — `researcher` получает `READ_ONLY_TOOLS | browser_open/screenshot | web_search/fetch | ALWAYS`, `browser` — только браузер и `web_fetch`, `coder` — чтение/поиск/правка и web, `lead` — всё вышеперечисленное плюс `spawn`/`wait_children`. Расширения прав не требуется.
- **W047-11** (`cycle_protocol.py`, `loop.py`, `sidecar.py`, `protocol.ts`, `normalizer.ts`, `reducer.ts`): добавлено событие `todo.updated` (`items`, `counts`), эмит из `todo_write` (с `redact`), учёт в `_idle.record_progress()`, валидация и заполнение `r.tasks` в Desktop reducer для реальной пилюли «Задачи N/M».

### Пойманные баги на W1
1. В `config.py::parse` раздел `"subagents"` не был в списке разрешённых верхнеуровневых разделов (`ConfigError: неизвестные разделы: subagents`).
2. Префикс наблюдения `denied: ` в `loop.py::_approval_block` ожидается контрактом и тестами — суффикс `(повтор ... / другое ...)` перенесён после `{ask}`.

### Точечные проверки W1
- `pytest -q tests/test_v0147_w1_limits.py tests/test_limits.py tests/test_v0145_z2_session_loop.py` → `49 passed in 2.20s`
- `pytest -q tests/test_max_children_per_batch.py tests/test_protocol_contract.py tests/test_v0146_z2_children_events.py tests/test_sidecar_protocol.py` → `40 passed in 1.11s`
- `npm run typecheck` (Desktop) → `exit 0`

## W2 — Дизайн, обрезки и правая панель

- **W047-06** (`CycleFeed.tsx`, `PlanCard.tsx`, `ContextXray.tsx`): заменены молчаливые обрезки списков (`.slice(0, 3)`, `.slice(0, 6)`, `.slice(0, 8)`) на явный счётчик `+N` и раскрытие полного списка по клику.
- **W047-07** (`ConversationPane.tsx`): убрана обрезка заголовка `current?.goal?.slice(0, 80)` — полный текст рендерится с CSS ellipsis и `title`.
- **W047-08** (`chat.css`): для `.hc-decide` добавлен внутренний скролл (`max-height: min(62vh, 520px); overflow-y: auto`), смягчена `:focus-visible` рамка (`1.5px solid var(--fg-3)`), зафиксировано левое выравнивание опций (`justify-content: flex-start`).
- **W047-09** (`CycleRightPane.tsx`, `inspectors.css`): добавлен счётчик открытых находок (`status === "open"`) на кнопку цикла, компактный переключатель `<select>` между циклами папки при `folderRuns.length > 1`, `title` на контекст прогона, удалён дубликат сообщения «Вкладки не найдены».
- **W047-10** (`mockups-visual.spec.ts`): точечный визуальный прогон `--workers=1 -g "approve:|running:"` (dark + light).
- **W047-14** (`EngineBadge.tsx`): оставлен — используется в `tests/ui/offline-degradation.test.tsx`; записей в `unwired-allowlist.json` нет.

### Пойманные баги на W2
1. В `CycleRightPane.tsx` была дублирующая строка «Вкладки не найдены» (строки 123 и 133).
2. Тип `run.findings` в `CycleRunSnapshot` — массив `CycleFinding[]` со статусом `"open"`, а не обёртка `{ findings }`.

### Точечные проверки W2
- `npm run typecheck` → `exit 0`
- `npx vitest run tests/ui/context-xray.test.tsx tests/ui/cycle-plan-before-edit.test.tsx tests/ui/cycle-right-pane.test.tsx tests/ui/cycle-tool-folding.test.tsx tests/ui/offline-degradation.test.tsx tests/ui/phase2-real-cycle.test.tsx` → `6 passed (14 tests)`
- `npx playwright test --workers=1 e2e/mockups-visual.spec.ts -g "approve:|running:"` → `4 passed (10.2s)`

## W3 — Пресеты и полировка

- **W047-12** (`conversations.ts`, `App.tsx`): добавлен `studio.openSessionThread(sessionId, title, note)`; при `presets.apply` с непустым `result.session` окно теперь создаёт/выбирает тред `session:<id>` и переключается на него вместо пассивного уведомления «пока не переключается».
- **W047-13**: **осознанно отложено** до контракта IPC 5 — `bridge-contract.json` (контракт 4) ограничивает поверхность `presets.list|show|save|apply|delete`; добавление `presets.import` (`--trust`) требует отдельного ревью безопасности и нативного диалога выбора файла.
- **W047-16**: зафиксировано правило памяти для 14 GiB машин — Playwright web и Electron e2e всегда запускать с `--workers=1` и точечным фильтром (`-g "..."` / конкретный spec). Точечный прогон `mockups-visual.spec.ts -g "approve:|running:"` с `--workers=1` занял `10.2s` без всплесков памяти.

### Точечные проверки W3
- `npm run typecheck` → `exit 0`
- `npx vitest run tests/ui/presets*.test.tsx tests/ui/cycle-presets.test.tsx` → `2 passed (10 tests)`
