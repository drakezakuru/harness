# Этап 3b — постоянные привязки и безопасное recovery

Дизайн записан до кода, 2026-10-22. Основания: AGENTS.md (вложенных в harness,
backend не найдено), dontdo/ЗАПРЕТЫ.md, 00-ОБЗОР.md, КОНТРАКТ-API-WORKER.md,
docs/OWNER_DECISIONS_2026-10-21.md и решения владельца. Два UI используют общий
swarmdeck control plane; старый harness/backend SQLite stub не подключается.

## Минимальное обратно-совместимое решение

Используем существующий `AgentRun.adapter` JSONB: отдельный versioned namespace
`harness_binding_v1`, сохраняя digest и все чужие ключи. Нет нового scheduler,
таблицы задач или миграции: колонка уже отображена в core/models/core.py и создана
существующими Alembic migrations. Миграционный head при обследовании — 0081;
корневая migrations/ — историческая очередь, не место новой схемы.

Внутренний репозиторий общего backend работает в переданной AsyncSession,
без собственного engine/commit. Control → root/task → run → chat locks; owner
проверяется по root.created_by и ChatSession.created_by, не created_by ребёнка.
Для нового binding/receipt проверяются active run, attempt, lease ID/run epoch,
stop/restore epoch, dispatch/paused, expiry и лидер. После revoke разрешены только
read/reconciliation/физический ack точного старого receipt, не новая работа.
Вызовы — trusted control-plane API для будущего actuator, не публичный endpoint
и не альтернатива существующей C01 run-token authentication.

IDs: task_id = Task.id; run_id = AgentRun.run_id; chat_session_id = ChatSession.id;
runtime_session_id — отдельный UUID локального harness журнала (не ChatSession.id);
workspace_ref — UUID AgentBootstrap.workspace_ref, в нынешнем actuator это task.id.
server_id — доверенный opaque server-profile UUID, НЕ автоматически RoyNode.id или
AgentRun.holder_id. workspace_revision — непрозрачная revision доверенного активного
server snapshot (не mtime/локальный путь); без настоящего sync она fixture-only.
Хранятся также attempt_no, lease_id, run_epoch, stop_epoch, restore_epoch и receipt_id.
root.1 остаётся локальным label и не превращается в child Task UUID.
Ни bootstrap run_token, ни goal/actions, ни пути/секреты не сохраняются в binding.

Receipt атомарно записывает execution_unknown **до** входа в runtime. Потеря ответа,
перезапуск, duplicate возвращают тот же receipt без запуска. Неизвестное исполнение
не повторяется даже после expiry/новой попытки: новый binding того же task требует
отсутствия старых незавершённых binding receipts. Отсутствующий binding/receipt или
inventory orphan дают reconciliation_required; unknown inventory не равен пустому.
Физический ack — отдельный факт quiescence: только trusted runtime observation,
точный receipt/fence, подтверждённый выход и явно пустой inventory. Он не меняет
Task.state/AgentRun.status, не означает cancelled/completed и не заменяет C15 barrier
или существующий tasks.cancel_task (там logical cancellation + revoke).

## Граница реализации и точный production блокер

Можно сейчас реализовать и offline проверить общий репозиторий и harness driver,
который с ним работает через существующий OfflineWorker/FakeRuntime. Restart driver
не восстанавливает FakeTransport как источник истины и не вызывает run_task повторно.
SQLite допускается только как isolated тестовый SQLAlchemy fixture для реальных ORM
таблиц Task/AgentRun/ChatSession; это НЕ deployment backend или доказательство PG locks.

Production wiring в actuator пока не выполняется: не определены доверенный server
profile enrollment/custody и activation authority для server workspace revision,
и нет физического inventory adapter harness для всех процессов/детей. AgentBootstrap
не принимает adapter_ref.name='harness'; менять WIRE или выдавать loop за production
harness без отдельного адаптера нельзя. SSH/sync/management решения остаются в §3
00-ОБЗОР.md. Это блокер live transport/приёмки, не вопрос владельцу о формате JSON,
receipt UUID, lock ordering или выборе существующей колонки.

## Проверка

Нужны offline tests сохранения/новой сессии/нового driver, duplicate/conflict,
owner/server isolation, stale fence/expiry/revoke, orphan/unknown execution,
unknown/непустой inventory, physical ack без изменения logical статусов, сохранение
чужого adapter namespace. Весь harness и релевантные unit backend tests; PG migration,
JSONB/locks/concurrent transactions не считать проверенными без изолированного PG.
## Фактический результат

Реализованы `backend/swarmdeck/services/harness_bindings.py`,
`harness/src/harness/persistent_worker.py`, `harness/tests/test_persistent_worker.py`;
обновлены `harness/pyproject.toml` (pytest root для dontdo guards), этот документ и
`00-ОБЗОР.md`. Общий backend не создаёт engine/свои таблицы/очередь; использует C01
`_authorize_run_locked` для первых binding/claim, существующие locks и AsyncSession.
Все прежние adapter keys сохраняются. Receipt/ack — evidence, не task/result status.
Старые runs без binding тоже блокируют новую попытку: terminal logical status не
является доказательством физической остановки. Адаптер для migration legacy receipts
не реализован; ручное стирание namespace не разрешает повтор.

- `cd harness && python3 -m pytest -q`: **222 passed in 7.14s**, из них 22 новых
  persistence/recovery случая. Fixtures используют только временный SQLite файл и
  реальные ORM mappings; clock и ARRAY projection заменяются в пределах теста.
- Backend offline: `PYTHONPATH=.:.. python3 -m pytest -q -o addopts=''
  --import-mode=importlib -m 'not pg' tests/unit/test_wire_types.py
  tests/unit/test_wire_operation_dto.py tests/unit/test_agent_loop.py
  tests/unit/test_agent_journaling_edges.py tests/unit/test_agent_actions.py
  tests/unit/test_agent_report.py tests/unit/test_agent_names.py
  tests/unit/test_remote_runtime_client.py tests/unit/test_hostctl_sandbox_runtime.py
  tests/unit/test_artifact_storage_guards.py`: **264 passed**, 1 существующий
  PendingDeprecationWarning python_multipart.
- Первые прогоны выявили ошибки synthetic fixture (ARRAY projection, обязательные
  profile/WIRE поля, copied revoked status нового run); исправлены только новые тесты.
  Стандартный backend pytest не стартовал из-за отсутствия psycopg в PG plugin;
  plugin отключён через addopts. Namespace imports tests.unit исправлены режимом
  importlib без изменения существующих тестов.
- `git diff --check`, `git diff --cached --check`, syntax compile и whitespace новых
  untracked файлов проверяются отдельно перед итогом (новые файлы не staged).

**Не проверено:** PG JSONB/row locks/concurrent writers/production grants и миграции,
живое restart/adoption inventory, AgentBootstrap→harness actuator и физический C15
барьер. Изолированный разрешённый PG fixture в текущем runtime не подтверждён,
psycopg отсутствует; PG/внешние сервисы не запускались. Не запускались SSH/VPS/rsync,
реальная модель/ключи, deploy/commit/push; UI и чужие правки сохранены. Полный harness
включает существующие локальные loopback fixtures, не внешние сервисы.

**Следующий шаг:** отдельный разрешённый PG fixture и concurrency tests, затем
trusted enrollment/workspace authority и runtime observation/bootstrap bridge.
Общие owner-scoped read DTO для двух UI и матрица паритета — после этого, не этот
этап. Durable recovery здесь намеренно показывает unknown, а не автоматически
resume/retry; после crash до исполнения это может требовать ручной reconciliation.
