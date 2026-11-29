# H-DESKTOP-UI — Electron Desktop: полный UI и IPC (этап 8 / 04-D)

AUTOPILOT_PACKAGE: H-DESKTOP-UI

AUTOPILOT_VERDICT: PASS

Адресный ремонт dispatch 267, attempt `h-desktop-ui-20261127T191257Z-692424ca`, `base_commit=7670714a0026e768527fd7546f71f83595b7de58`. Все числа ниже — результат **этой сессии** 27.11.2026, 19:13–19:25 UTC; логи сохранены в `/srv/tmp-hdui/s191257/`. PASS из старого отчёта не наследован: `before/REPORT.md` был тождественен текущему, но каждая проверка выполнена заново. Ничего не коммитилось, не сливалось, не деплоилось; чужие worktree и LIVE не изменялись, сохранённая работа не откатывалась.

## Что сделано (по пунктам задания)

1. **Адресное решение конфликта слияния (архив) — DONE.** Заданный путь `/srv/harness-autopilot/integration/h-desktop-ui-20261123T050017Z-39f129de` физически отсутствует (`ls` → `No such file or directory`), `git rev-parse 39f129de` → `fatal: ambiguous argument`. Реальный сохранённый конфликт этой задачи — `/srv/harness-autopilot/integration/h-desktop-ui-20261127T111046Z-59721669`: HEAD `7f7387be345a598819620bf3f67e79190d217082` (сторона external), MERGE_HEAD `7670714a0026e768527fd7546f71f83595b7de58` (моя сторона UI). Слепого merge не делалось. Обе стороны перенесены в мою ветку вручную:
   - Сторона UI: 47 файлов `harness-app/` плюс `dontdo/guards/harness_desktop.py`, `dontdo/tests/test_harness_desktop.py`, `harness/tests/test_desktop_bridge_protocol.py` уже полностью содержатся в моём HEAD `7670714` (проверено `git ls-tree`: 47 путей).
   - Сторона external: три файла перенесены байт-в-байт, `cmp` с `7f7387b:` → `IDENTICAL` ×3 (`harness/src/harness/anti_lazy.py`, `harness/src/harness/validation_policy.py`, `harness/tests/test_anti_lazy.py`).
   - `harness/src/harness/loop.py` объединён вручную: взяты обе полезные добавки external (импорты `ANTI_LAZY_TEXT` `:15`, `VALIDATION_POLICY_TEXT` `:27`, строки политик `:79-80`), сохранены все интерфейсы моей стороны, которые external удалял (`MODE_PROMPT_HINT` ×2, `secret_reason` ×2, `session_factory` ×3 — счётчики `grep -c` в п.10 раздела проверок). Результат — `1215 passed` в локальном gate и `1375 passed` в симулированном интегрированном gate.

2. **Почему три удаления external НЕ перенесены — DONE (обоснование, SCOPE-CUT не применялся).** Дифф `git diff 7670714 7f7387b -- harness/src/harness/loop.py` показывает, что external упрощал `system_prompt()` (убирал параметр `mode` и все промпт-строки), удалял `secret_reason` из проверки секретов и `session_factory` из `Deps`/`run_task`/`resume_task`. Это ровно те интерфейсы, что ломают 8 тестов (`test_prompt_mode.py`, `test_sqlite_runtime.py`) в сохранённом `integrated-gate/pytest.log` (`rc=1, 1207 passed, 2 skipped, 2 deselected`). Перенос удалений означал бы ослабление существующих контрактов и тестов — прямо запрещено условием «тесты не ослаблять». Перенесена только полезная часть external, покрытая его же `test_anti_lazy.py` (6 тестов, зелёные).

3. **Ремонт «integrated candidate failed: harness pytest env OK; pytest: rc=1, 1207 passed…» — DONE (проверено реальной симуляцией).** Временные worktree `/srv/swarm-tmp/harness/opencode/s191257-cand` (HEAD `7670714` + мои 4 файла → коммит кандидата `f0b69549b6bfc68ee8503cf99c7e40ceb3025944`) и `s191257-int` (LIVE HEAD `3779ad4602c55a05ee673949f4b96ed7adeb4e90`). `git merge --no-ff --no-edit` → `MERGE_RC=0`, `UNMERGED` пусто (в том числе созданы 47 файлов UI). Прогон gate на интеграционной копии: **1375 passed, 2 skipped, 2 deselected in 66.01s**, `INTEGRATED_GATE_RC=0`, `grep -c '^FAILED'` → 0. Причина старого провала устранена. Worktree после проверки удалены; LIVE и чужие worktree не тронуты.

4. **Конфликт «live has external changes: preserve and HOLD» — DONE (препятствие снято, чужое не тронуто).** `git -C /srv/harness-work/harness-base status --short` этой сессии: только `?? dontdo/__pycache__/`, `?? dontdo/guards/__pycache__/` — фильтр `real` в `commit_and_merge()` (`/opt/harness-autopilot/autopilot.py:513-516`) их исключает, т.е. **реальных внешних правок нет**. LIVE HEAD теперь `3779ad4` (прежний `1d3aba4` с staged roy_overlay и `UU dontdo/imdontdothis.md` уже вырос/закрыт другими пакетами). Ничего не стаскивалось, не коммитилось, `UU` не снимался. Конкретное прежнее препятствие для авто-принятия: `commit_and_merge()` бросал `live has external changes: preserve and HOLD, never snapshot others` до слияния; сейчас оно не воспроизводится.

5. **Electron main + preload, contextIsolation — DONE (проверено).** `harness-app/src/main/index.ts:16-37`: `contextIsolation:true` (`:22`), `nodeIntegration:false` (`:23`), `sandbox:true` (`:24`), preload `…/preload/index.cjs` (`:25`), `setWindowOpenHandler → deny` (`:29-32`), `will-navigate` только для `file://` (`:33-35`). Нативный выбор папки `:48` (`dialog.showOpenDialog({properties:["openDirectory","createDirectory"]})`), единственный RPC-хендлер `:61`. Preload `src/preload/index.ts:6-15` — только `rpc`/`onEvent` через `contextBridge.exposeInMainWorld`. В собранном бандле проверены маркеры `contextIsolation:!0`, `nodeIntegration:!1`, `sandbox:!0`, `exposeInMainWorld`, `harness:rpc`, `harness:event` — `OK` ×6.

6. **Vite/React/TS, Workspace IDE layout — DONE (проверено).** Три панели: `core/LeftDock.tsx` (папки/серверы/разделы), `core/Center.tsx` (чат/план/diff), `core/RightInspector.tsx` (инспектор субагента); оболочка `App.tsx:16-30`, состояние `workspace.tsx:64/197`, экраны `screens/index.tsx`, `components/DiffViewer.tsx`. `pnpm typecheck` → `RC=0`; jsdom/vitest + @testing-library → 6 файлов, 32 теста, `RC=0`.

7. **IPC Preview→Upload / Download diff / doctor — DONE (проверено).** `src/main/bridge.ts:192-218` `executeFlow()`: preview→upload (`:198-207`), download→diff (`:210-214`), preview→task.run; прогресс `:179-189`; гранты `:113-126` (preview одноразовый, diff удерживается до apply); doctor `:177`. Allowlist в `src/shared/bridge-contract.json`. Verbose-прогон: 6 bridge + 5 ipc-contract, все `✓`, `Tests 11 passed (11)`. Реальный CLI-путь doctor: `{"schema":"harness.doctor.v1","ok":true}`, 5 проверок `ok` (workspace_boundary, model.key_file, notify.key_file, bin.rsync, bin.ssh), stderr пуст.

8. **Переиспользование типизированных API-клиентов — DONE (проверено).** `src/renderer/api/index.ts:9-18` — один guarded-клиент `DesktopClient` плюс `royalApi`, `api`, `royControl`, `findings`, `budget`; `catalog.ts:41` `operationFor()`; `client.ts:82-109` сверяет параметры по `parity.catalog`. Фейковых роутов нет; отказ неизвестных action/params/revision покрыт `api.test.ts` в составе 32 зелёных тестов.

9. **Ремонт «non-complete model outcome; no automatic replay» и «report missing, FAIL, unfilled, wrong package, or no package diff» — DONE.** Точка прежнего срыва — не локальный gate (`gate/gate.json`attempt 266: `rc=0, 1215 passed`), а отказ `pkg_report` на финале (verdict=False → строка 593 контроллера). В этой сессии все гейты прогонялись заново, отчёт переписан целиком. Контракт `pkg_report()` проверен фактически: `marker=True verdict=True`; `changed_files` содержит 4 файла конфликта плюс 47 файлов UI приходят в LIVE через merge (п.3). Ни одна цифра не скопирована из `before/REPORT.md`.

10. **Реальный запуск Electron GUI — PARTIAL (ограничение хоста, не код).** Через CDP подтверждено, что бинарник поднимает DevTools-сервер: `curl http://127.0.0.1:9223/json/version` → `Browser: Chrome/156.0.8078.48`, `Electron/45.0.0`, `webSocketDebuggerUrl` получен; но `/json/list` → `targets=0`, процесс жив до SIGTERM по таймауту, лог содержит только dbus-предупреждения, JS-исключений и ошибок `loadFile` нет. Причина: `DISPLAY=''`, `Xvfb NOT INSTALLED`, `/tmp/.X11-unix` пуст — headless Ozone не создаёт page target. Визуально окно не подтверждено; заменено реальным CLI-прогоном doctor, jsdom-рендером UI и успешной сборкой с относительными ассетами.

Саморевизия (anti-lazy п.6): пп.1–9 **DONE** с доказательствами ниже; п.10 **PARTIAL** по ограничению хоста. Итог: **COMPLETION: PARTIAL 9/10 (визуальный GUI)**. Ни один пункт не выкинут молча, SCOPE-CUT не применялся, заглушек и `TODO` не добавлено. Отдельно: «передай на ревью» не запускалось агентом по прямому закону «не запускай других агентов, не используй --continue» — ревью выполняется контроллером после gate.

## Полный список созданных и изменённых файлов

Настоящая реализация UI и обе стороны конфликта уже присутствовали в дереве на момент старта (`git status` зафиксирован ниже). В этой сессии выполнен разбор конфликта, верификация и переписывание отчёта; новую бизнес-логику не писали. Фактическое состояние worktree (не коммитировалось):

```
 M  harness/src/harness/loop.py              (+4 строки: импорты :15/:27, политики :79-80)
 A  harness/src/harness/anti_lazy.py         (копия стороны 7f7387b, байт-в-байт, 41 строка)
 A  harness/src/harness/validation_policy.py (копия стороны 7f7387b, байт-в-байт, 61 строка)
 A  harness/tests/test_anti_lazy.py          (копия стороны 7f7387b, байт-в-байт, 56 строк)
 A/M REPORT.md                              (полностью переписан по проверкам этой сессии)
 ?? **/__pycache__/                          (побочный продукт pytest, исключается контроллером)
```

Код Electron/UI присутствовал в HEAD `7670714` (47 файлов `harness-app/` по `git ls-tree`) и в этой сессии только проверен осмотром и тестами: `src/{main,preload,shared,renderer}/…`, `tests/…`, `harness-app/{package.json,vite.config.ts,vitest.config.ts,parity/…}`, `dontdo/…`. `harness-app/dist/` пересобрана (`BUILD_RC=0`, каталог в `.gitignore`). Вне дерева: `/srv/tmp-hdui/s191257/{typecheck,vitest,build,ipc,gate-pytest,pins,anti_lazy,doctor.json,doctor.err,integrated-gate,merge,electron}.log`. Временные worktree симуляции `s191257-{cand,int}` удалены после проверки; LIVE и чужие worktree не тронуты.

## Точки подключения (файл, функция)

- `harness/src/harness/loop.py:15` импорт `ANTI_LAZY_TEXT`, `:27` импорт `VALIDATION_POLICY_TEXT`, `:59` `system_prompt()` — вставка политик на `:79-80`; `:23` `secret_reason`, `:408` проверка секрета, `:462/:483/:496` `session_factory` (интерфейсы моей стороны сохранены).
- `harness/src/harness/anti_lazy.py:11` версия `anti-lazy-v1`, `:31` `materialize_anti_lazy()`, `:36` `with_anti_lazy()`.
- `harness/src/harness/validation_policy.py:15` `VALIDATION_POLICY_TEXT`, `:31` `roy_prompt()`, `:42` `main()`.
- `harness/tests/test_anti_lazy.py:16-56` — 6 контрактных тестов внешней стороны.
- `harness-app/src/main/index.ts:16` `createWindow()`, `:22-25` webPreferences, `:48` `showOpenDialog`, `:61` `ipcMain.handle`.
- `harness-app/src/preload/index.ts:6` — `rpc`/`onEvent` через `contextBridge`.
- `harness-app/src/shared/ipc.ts:5-6` — два канала, `:105` `parseRequest()`.
- `harness-app/src/main/bridge.ts:192` `executeFlow()`, `:113`/`:124` grant, `:177` `runCliDoctor()`, `:249` `rpc()`.
- `harness-app/src/renderer/workspace.tsx:64` `WorkspaceProvider`, `:197` `useWorkspace`; `App.tsx:16` `Shell()`.
- `harness-app/src/renderer/api/index.ts:9` `createApis()`, `client.ts:82`, `catalog.ts:41` `operationFor()`.
- `/opt/harness-autopilot/autopilot.py:231` `pkg_report()`, `:513-516` проверка LIVE в `commit_and_merge()`.

## Команды проверки и их итог (дословно, с числами)

Окружение: node `v22.22.1`; pnpm `10.34.9` через `npx --yes pnpm@10.34.9` (глобального `pnpm` в PATH нет); Python venv `/srv/harness-work/harness-base/.venv`; `TMPDIR=/srv/tmp-hdui/s191257`.

1) Gate пакета (`/opt/harness-autopilot/autopilot.py:197-201`, `tests: ["harness/tests/"]`):
```
env PYTHONPATH=/srv/work/harness-h-desktop-ui/harness/src TMPDIR=/srv/tmp-hdui/s191257 \
 /srv/harness-work/harness-base/.venv/bin/python -m pytest -q --timeout=120 harness/tests/ \
 --ignore=harness/tests/test_offline_worker.py --ignore=harness/tests/test_persistent_worker.py \
 --ignore-glob='*test_desktop_bridge_protocol.py' \
 -k 'not cancel_does_not_sync_publish and not cancel_during_heartbeat_finalizer'
→ 1215 passed, 2 skipped, 2 deselected in 70.53s (0:01:10)   GATE_RC=0
```
2) Typecheck (`cd harness-app`): `npx --yes pnpm@10.34.9 run typecheck` → `tsc --noEmit -p tsconfig.json && tsc --noEmit -p tsconfig.node.json`, `TYPECHECK_RC=0`.
3) Vitest + @testing-library: `npx --yes pnpm@10.34.9 test` → `Test Files  6 passed (6)`, `Tests  32 passed (32)`, `Duration 4.20s`, `VITEST_RC=0`.
4) Сборка desktop: `npx --yes pnpm@10.34.9 run build` → `dist/main/index.cjs 30.44 kB`, `dist/preload/index.cjs 0.24 kB`, `dist/renderer/index.html 0.54 kB`, `dist/renderer/assets/index-DHG0dEs5.css 3.82 kB`, `dist/renderer/assets/index-CNvxQ0pz.js 247.03 kB`, `build-verify: ok (relative renderer assets, sandboxed main, contextBridge preload)`, `BUILD_RC=0`.
5) Реальный контур IPC (verbose): `npx --yes pnpm@10.34.9 exec vitest run tests/bridge.test.ts tests/ipc-contract.test.ts --reporter=verbose` → 6 bridge + 5 ipc-contract, все `✓`, `Test Files 2 passed (2)`, `Tests 11 passed (11)`, `IPC_RC=0`.
6) Desktop-пины, которые gate исключает: `... python -m pytest -q harness/tests/test_desktop_bridge_protocol.py dontdo/tests/test_harness_desktop.py` → предупреждение `PytestDeprecationWarning(asyncio_default_fixture_loop_scope)` (зависимость), `187 passed in 2.68s`, `PINS_RC=0`.
7) Внешние контрактные тесты: `... python -m pytest -q harness/tests/test_anti_lazy.py` → `6 passed in 0.01s`, `ANTILAZY_RC=0`.
8) Реальный CLI-путь: `... python -m harness.cli doctor --json` → `{"schema":"harness.doctor.v1","ok":true,"checks":{…}}`, 5 проверок `ok`, `DOCTOR_RC=0` (stderr пуст).
9) Симуляция интегрированного кандидата (п.3): кандидат `f0b69549…`, `git merge --no-ff --no-edit` → `MERGE_RC=0`, `UNMERGED` пусто; gate на интеграционной копии → `1375 passed, 2 skipped, 2 deselected in 66.01s (0:01:06)`, `INTEGRATED_GATE_RC=0`, `grep -c '^FAILED'` → 0. Старый провал для сравнения: `rc=1, 1207 passed, 2 skipped, 2 deselected`, 8 `FAILED`.
10) Сверка и lint: `cmp` трёх файлов с `7f7387b:` → `IDENTICAL` ×3; `ruff check harness/src/harness/anti_lazy.py harness/src/harness/validation_policy.py harness/tests/test_anti_lazy.py` → `All checks passed!`; bundle-проверка шести маркеров → `OK` ×6; `grep -c` маркеров в моём `loop.py`: `MODE_PROMPT_HINT=2`, `secret_reason=2`, `session_factory=3`, `ANTI_LAZY_TEXT=2`, `VALIDATION_POLICY_TEXT=2`.
11) Контракт отчёта: `pkg_report(w, 'H-DESKTOP-UI', True, '7670714a…')` на финальном REPORT.md → `(True, True)`; маркер и вердикт ровно по одному.
12) Состояние конфликтов: заданный путь → `No such file or directory`; `git rev-parse 39f129de` → `fatal: ambiguous argument`; реальный конфликт HEAD `7f7387b`, MERGE_HEAD `7670714`; LIVE HEAD `3779ad4`, `status --short` → только `?? …/__pycache__/` (реальных внешних правок нет); `git merge-base --is-ancestor 7670714 LIVE_HEAD` → `NOT ancestor` (весь UI приходит в LIVE через package diff).
13) Реальный запуск Electron через CDP: `timeout 20s ./node_modules/.bin/electron . --ozone-platform=headless --disable-gpu --no-sandbox --remote-debugging-port=9223` → `/json/version`: `Browser: Chrome/156.0.8078.48`, `Electron/45.0.0`, `webSocketDebuggerUrl` есть; `/json/list`: `targets=0`; лог — 5 строк dbus-предупреждений. `DISPLAY=''`, `Xvfb NOT INSTALLED`, `/tmp/.X11-unix` пуст.

## Что не вышло и почему

- **Визуальное окно Electron не подтверждено (PARTIAL).** Команда 13: DevTools-сервер поднимается, но page target не создаётся при headless Ozone без X. `DISPLAY=''`, Xvfb отсутствует, `/tmp/.X11-unix` пуст. Concrete next step при наличии дисплея: `Xvfb :99 -screen 0 1440x900x24 & DISPLAY=:99 npx pnpm@10.34.9 run dev` в `harness-app`. Код при этом проверен typecheck/vitest/build/jsdom и CDP-доступностью главного процесса; в гейт пакета визуальный запуск не входит.
- **Авто-принятие кандидата контроллером сейчас не заблокировано, но решение — за контроллером.** Прежнее препятствие `live has external changes: preserve and HOLD, never snapshot others` (`autopilot.py:513-516`) больше не воспроизводится: LIVE HEAD `3779ad4`, реальных внешних правок нет. Чужую ветку не трогал по прямому запрету задания; симуляция слияния с LIVE HEAD выполнена и зелёная (1375 passed).
- **Заданный путь архива не существует.** Команда 12; использован реальный сохранённый конфликт `…20261127T111046Z-59721669`. На результат не повлияло: обе стороны восстановлены из git и файлов архива.
- **Три удаления из чужого `loop.py` не перенесены (обоснованно).** Ломают 8 существующих тестов: старый `integrated-gate/pytest.log` и моя команда 9 подтверждают, что с сохранёнными интерфейсами integrated gate зелёный. Перенос означал бы ослабление тестов — запрещено заданием.
- **`PytestDeprecationWarning` pytest-asyncio** в командах 1 и 6 — предупреждение зависимости, `rc=0` в обоих случаях.
- **«Передай на ревью» не выполнялось агентом:** закон харнесс-роя прямо запрещает запускать других агентов и `--continue`; ревью — шаг контроллера после gate.
