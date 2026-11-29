# harness-app — Electron Desktop (этап D, полный UI)

Десктопный клиент SwarmDeck: **трёхпанельный Workspace IDE** над типизированным локальным мостом к установленному CLI `harness`. Собранный UI использует только разрешённые контрактом операции; рендерер не знает ни argv, ни путей, ни роутов.

## Структура

```
src/shared/bridge-contract.json  единственный источник argv-шаблонов (pin: harness/tests/test_desktop_bridge_protocol.py)
src/shared/contract.ts           типы, валидаторы параметров, buildCommand (argv только по шаблону)
src/shared/ipc.ts                типизированный RPC, разбор и отказ неизвестных полей, flow.start, категории exit-кодов
src/main/index.ts                Electron main: contextIsolation:true, nodeIntegration:false, sandbox
src/preload/index.ts             window.harnessDesktop: только rpc() и onEvent()
src/main/bridge.ts               мост папок, multi-step flows (Preview→Upload, Download→diff, run), прогресс и гранты
src/main/runner.ts               spawn(argv[], shell:false) + таймаут + лимит вывода + JSONL-фреймы
src/main/guard.ts                папка из нативного диалога, pinned fingerprint, исключения секретов
src/main/store.ts                реестр папок, привязка задачи, clearTaskCursor
src/renderer/api/*               типизированные клиенты: royalApi, api, royControl, findings, budget поверх parity-каталога
src/renderer/workspace.tsx       состояние и действия трёх панелей (events, progress, diff, doctor)
src/renderer/core/*              левый док, центр (чат/план/diff), правый инспектор субагента
src/renderer/screens/*           экраны разделов, все данные — из типизированных API-клиентов
src/renderer/components/*        DiffViewer с явным выбором файлов для apply
parity/MATRIX.md                 матрица функционального паритета (§4 плана 04)
parity/matrix.json               машинная версия матрицы
```

## Локальный мост папок

| Метод моста | Операция контракта | Запускаемая CLI-команда |
|---|---|---|
| `selectDirectory()` | нативный диалог | — |
| `previewSync(folder)` | `sync.preview` | `harness sync preview --json` |
| `uploadWorkspace(folder, profile)` | `sync.upload` | `harness sync upload --json --key-file … --known-hosts …` |
| `downloadWorkspace(folder, stagingId, runId)` | `sync.download` | `harness sync download --json …` |
| `applyDiff(folder, stagingId, files)` | `sync.apply` | `harness sync apply --json --files …` |
| `runCliDoctor()` | `doctor` | `harness doctor --json` |

## Десктопные потоки

| Действие UI | Что делает main | Прогресс |
|---|---|---|
| «Выбрать папку» | нативный `dialog.showOpenDialog`, `assertBoundFolder`, реестр папок | — |
| Preview → Upload | `sync.preview` (issues grant) → `sync.upload` (consumes grant) | events `progress` на каждом шаге |
| Download & Diff | `sync.download` → `sync.diff`, затем diff-инспектор | events `progress`, diff обновляется автоматически |
| Doctor | `doctor` через тот же типизированный IPC | результат в доке |
| Чат → задача | `sync.preview` → `task.run`, prompt только через stdin | events `progress` |

Хост сервера **не** попадает в argv: он проверяется по pinned `SHA256:`-fingerprint, SSH-идентичность задаётся профилем (`HARNESS_KEY_FILE` / `HARNESS_KNOWN_HOSTS`). Пароль живёт только в памяти main-процесса и передаётся в env ребёнка.

## Проверки

- `npm run typecheck` — `tsc` для рендерера/тестов и для main/preload.
- `npm test` — vitest: контракт, IPC, bridge flows, API-клиенты и UI на `@testing-library/react` (jsdom).
- `npm run build` — три бандла Vite: main, preload, renderer.
- Python-контракт: `cd harness && PYTHONPATH=src:../backend:.. pytest tests/test_desktop_bridge_protocol.py tests/test_desktop_resources.py -q`.

## Границы

Не коммитить, не сливать в main, не деплоить — контроллер после gate. Секреты не писать в код/логи; `argv` всегда массив, `shell: false`.
