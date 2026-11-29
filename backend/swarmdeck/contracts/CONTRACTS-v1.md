# H-API contracts v1.0.0 — этап 1 плана 05

Версия контракта: **1.0.0** (`swarmdeck.contracts.version.CONTRACT_VERSION`).
Независима от Wire v0.2: transport-конверт команд остаётся `schema_version="0.2"`.

## Совместимость

- Заголовок клиента `X-Contract-Version: <major>.<minor>.<patch>`; пустое значение = default `1.0.0`.
- Внутри мажора разрешены только аддитивные изменения: `1.0.x` клиент совместим с `1.4.x` сервером; `1.4` → `1.2` отклоняется.
- Неизвестное имя/несовместимая версия контракта → `unsupported_schema`; невалидное тело → `validation_error` без эха значений.
- Имена контрактов и модели фиксированы в `swarmdeck.contracts.registry.CONTRACTS`.

## Авторизация вызовов

| Клиент | Личность (устанавливает сервер) | Схема | CSRF на мутациях |
|---|---|---|---|
| `worker` | `PrincipalKind.run` | `Authorization: Bearer <run-токен>` | не требуется; проверяется `run_id` и срок lease |
| `cli` | `PrincipalKind.owner` | cookie `swarm_session` | обязателен `x-csrf-token` |
| `panel` | `PrincipalKind.owner` | cookie `swarm_session` | обязателен `x-csrf-token` |

`worker` не может создавать/steer/cancel/pause/resume/replay задачи и читать профиль через owner-маршруты;
`panel` не может вызывать `worker.check` / `worker.clean`. Решение принимает `contracts.auth.authorize`,
CallerKind личность не задаёт. Истёкшая owner-сессия → `unauthenticated`, истёкший run → `stale_run`.

## Интерфейсы

| Operation | Метод и маршрут | Кто может |
|---|---|---|
| `task.create` | POST `/api/tasks` | cli, panel |
| `task.read` | GET `/api/tasks/{task_id}` | worker, cli, panel |
| `task.steer` | POST `/tasks/{task_id}/steer` | cli, panel |
| `task.pause` / `task.resume` / `task.cancel` | POST `/api/tasks/{task_id}/{pause,resume,cancel}` | cli, panel |
| `task.replay` | POST `/tasks/{task_id}/replay` | cli, panel |
| `events.subscribe` | GET `/api/tasks/{task_id}/events` | worker, cli, panel |
| `node.profile` | GET `/api/roy/nodes/{node_id}` | worker, cli, panel |
| `worker.check` | POST `/api/harness/servers/{server_id}/checks` | worker, cli |
| `worker.clean` | POST `/api/harness/servers/{server_id}/cleanup/preview` (+ execute) | worker, cli |

Тела задач переиспользуют `wire.c02_commands` (`CreateTaskPayload`, `PausePayload`, `ResumePayload`,
`CancelPayload`); пресеты и cleanup — `wire.harness_operations` (`CheckPayload`,
`CleanupPreviewPayload`, `CleanupExecutePayload`). `CreateTaskPayload` уже несёт
`execution`, `server_id`, `chat_session_id`, `workspace_revision`; обратная совместимость
старых запросов сохраняется через `canonical_create_payload`.

Известный конфликт плана: `GET /api/roy/nodes` объявлен в двух роутерах; контракт `node.profile`
пользуется однозначным `/api/roy/nodes/{node_id}`. Разрешение конфликта списка — за интегратором.

## События

`events.envelope.v1`: `schema_version`, `event_id`, `sequence`, `occurred_at`, `correlation_id`,
`event` (дискриминированное тело), опциональные `task_id`/`run_id`/`session_id`.
Типы: `task.created`, `task.state_changed`, `run.started`, `run.heartbeat`, `run.finished`,
`steer.accepted`, `steer.delivered`, `steer.applied`, `cancel.requested`, `cancel.ack`,
`revision.activated`, `node.metrics`. `sequence` — cursor для reconnect; доставка повторного
`event_id` идемпотентна на стороне потребителя.

Fixtures: `swarmdeck/contracts/fixtures/v1.json` — 12 валидных примеров, проверяются
реестром контрактов в `backend/tests/unit/test_h_api_contracts_v1.py`.

## Точки подключения

- Сервер: `swarmdeck.api.auth.AuthContext` → `swarmdeck.contracts.auth.authorize`.
- Клиент: `swarmdeck.contracts.auth.required_auth_scheme(CallerKind.cli)` → login + CSRF в
  `harness/src/harness/owner_client.py`; worker — run-токен из `leases`.
- Валидация тела: `swarmdeck.contracts.registry.CONTRACTS.parse(name, raw)` /
  `swarmdeck.contracts.interfaces.validate_request(operation, raw)`.
- Общие DTO/C02 и роутер не изменены: интеграцию выполняет I по границе владения.
