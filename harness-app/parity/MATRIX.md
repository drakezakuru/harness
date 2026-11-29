# Матрица функционального паритета: панель ↔ desktop ↔ CLI

**Этап:** D (`:04-ПЛАН-ФУЛЛ-ХАРНЕСС.md`, §4 и §5/этап D). **Дата снимка:** 2026-11-22.
**Источник истины:** единый control plane `backend/swarmdeck`; desktop и CLI — только клиенты.

## Статусы (честно, без завышения)

| Статус | Что означает |
|---|---|
| `contract` | Операция зафиксирована в `src/shared/bridge-contract.json`, проходит реальный `harness.cli` argparse и даёт объявленный JSONL-фрейм; проверено `harness/tests/test_desktop_bridge_protocol.py`. |
| `scaffold` | Есть каркас экрана/панели и типизированный вызов, но полноценного UI нет (этот этап). |
| `cli-covered` | Реальная CLI-команда существует и покрыта тестами harness. |
| `e2e-pending` | Сквозной прогон через два UI — этап E, здесь не выполнялся. |

## Основная матрица (§4 плана)

| Категория и функция | Веб-панель (`panel/`) | Electron App (свой UI, stage D) | CLI (`harness`) | Источник в `backend/swarmdeck` | Статус |
|---|---|---|---|---|---|
| Чат с главным, планы, `dry-run`/`launch`/`critique` | `/chief` | Центральный чат + карточки планов (`Center` scaffold) | `harness chat` / `harness run` | `/api/v1/royal/sessions/*`, `/plans/*` | `contract` (task.run), `scaffold` UI |
| Дерево субагентов, живой стрим и кадры | `SubagentDrawer` | Правый инспектор (`RightInspector` scaffold) | `harness sessions show --agent` | `/api/v1/royal/tasks/{id}/tree`, `/stream` | `contract` (task.tree/task.follow), `scaffold` UI |
| Управление субагентом: `steer`, пауза, `replay` | `SubagentDrawer` | Инспектор: `task.steer`, `task.pause`/`unpause` | `harness sessions steer/pause` | `/api/v1/royal/tasks/{id}/steer`, `/pause-branch` | `contract`, `e2e-pending` replay |
| Привязка папки, `Preview → Upload`, `Download с diff` | Просмотр `workspace_revision` и серверного diff | `selectDirectory`, `previewSync`, `uploadWorkspace`, `downloadWorkspace`, `applyDiff`, `runCliDoctor` (локальный мост папок) | `harness sync preview/upload/download/diff/apply/rollback` | `harness.sync_transport` + SSH/rsync + ревизии | `contract` (все 6 операций) |
| Сервер: CPU/RAM/диск, воркер, чистка копий | `/roy/nodes`, `/roy/copies`, `/services` | Док сервера (scaffold), `server.status`/`worker` | `harness server status/worker/clean` | `/api/roy/nodes/*`, `/api/roy/copies/*`, `/api/host/*` | `contract` (status/worker), clean — CLI-only |
| Пресеты проверок (`pytest`, `typecheck`, `test`, `build`) | Кнопки в карточке задачи/сервера | Панель пресетов (scaffold), `server.check` | `harness server check <preset>` | серверный воркер, белый список | `contract`, `cli-covered` |
| Задачи, Asks, Approvals, Rollback | `/tasks`, `/asks`, `/approvals`, `/rollback` | Одноимённые разделы левого дока (scaffold) | `harness tasks`, `harness approvals` | `/api/tasks/*`, `/api/asks/*`, `/api/approvals/*` | `scaffold` UI, дрейф через `parity run` |
| Находки, Feed, Feeds | `/findings`, `/feed`, `/feeds` | Раздел «Разведка» (scaffold) | `harness parity run findings.*` | `/api/findings/*`, `/api/feed/*`, `/api/feeds/*` | `scaffold` UI |
| Бюджет, расход, токены, ключи, модели | `/budget`, `/usage`, `/tokens`, `/keys`, `/models` | Раздел «Бюджет и модели» (scaffold) | `harness status`, `harness doctor` | `/api/budget/*`, `/api/usage/*`, `/api/credentials/*` | `contract` (doctor), `scaffold` UI |

## Дополнительные строки stage D (контракт владельца)

| Функция | Desktop | CLI | Подтверждение |
|---|---|---|---|
| Профиль ресурсов десктопа | `desktop.resources.get/set` через IPC | `harness desktop-resources show/set` | `harness/tests/test_desktop_resources.py` |
| Политика исполнения и порядок моделей | `execution.policy.get/set`, `execution.models.get` | `harness execution-policy show/models/set` | `harness/tests/test_execution_policy_cli.py` |
| Типизированные действия владельца | `harness parity run <action>` через IPC | `harness parity list/run` | `harness/tests/test_parity_core_cli.py` |
| Открытие заново (replay курсора) | `task.reopen` → `clearTaskCursor` | `sessions events --from-start` | `test_desktop_bridge_protocol.py::test_clearing_only_the_cursor_equals_events_from_start` |

## Инварианты контракта (проверяются тестами)

1. `bridge-contract.json` — единственный источник argv-шаблонов; каждый шаблон парсится production `cli._build_parser()` (69 parametrized-тестов).
2. Рендерер не может передать `--offline`, `--exec`, `--shell`, `--eval`, `--live`, произвольный путь или команду: всё проходит `parseRequest` → `buildCommand`.
3. `argv` собирается массивом, `shell: false`; таймаут и лимит вывода есть на каждом вызове; повтор — только для идемпотентных чтений.
4. Пароль живёт только в памяти main-процесса и уходит в env ребёнка; на диск не пишется, в логи/фреймы не попадает.
5. Курсор задачи хранится в `<session.dir>/server-tasks/<uuid>.json`; очистка только `cursor` равносильна `sessions events --from-start`.

## Что НЕ покрыто в этом этапе

- Полноценный UI трёх панелей (только скелетон `LeftDock`/`Center`/`RightInspector`).
- Сквозной прогон «выбор папки → upload → задача → телефон → download → diff» (этап E).
- Сборка Electron-пакета и GUI-тесты (для доверенной операции, не этого воркера).
- Изменения в `panel/` — в этом пакете не трогались.
