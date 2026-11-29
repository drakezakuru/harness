# Общий API / worker для двух UI — этап 3

Записан 2026-10-22 **до реализации offline worker**. Основание: уточнение владельца
в `ПЛАНЫ/00-ОБЗОР.md` §1, `../../docs/OWNER_DECISIONS_2026-10-21.md` и
`../../docs/планы/ЗАДАЧА-2026-10-22.md`. Границы: `../../dontdo/ЗАПРЕТЫ.md`.
Это контракт совместимости и ограниченный исполняемый offline прототип, **не новый
публичный API**, не готовое серверное исполнение и не приёмка паритета UI.

## 1. Один источник истины и маппинг

Оба UI должны обращаться к существующему backend swarmdeck. Harness backend
`backend/api.py` + SQLite storage — старый stub (sleep/completed, stop без остановки,
нет полноценной auth); он не подключается к новому worker и не становится вторым
control plane. Его существующие файлы и чужие UI-изменения в этой работе сохраняются.

| Требование | Существующее ядро / контракт | Совместимость и пробел |
|---|---|---|
| Owner | `swarmdeck/api/auth.py:AuthContext`, `routes/tasks.py:owner_of`, `Task.created_by` | Личность только из authenticator; created_by у потомка нельзя автоматически считать владельцем дерева. Авторизация через корневую задачу/привязку owner, server, workspace, session, run. Проверка до чтения состояния, журналов, файлов и до возврата duplicate receipt |
| Создание/управление | `api/routes/tasks.py`, `wire/c02_commands.py`, `api/commanding.py`, `services/tasks.py`, `services/commands.py` | Использовать текущие CreateTaskPayload, envelope command_id/expected_revision и квитанции. Не вводить собственные create/start/stop endpoints и SQLite задачи |
| Task / субагент | `Task.id,parent_id,root_id,retry_of`, C02 TaskSnapshot; spawn создаёт child task | UUID выдаёт общий backend. Harness `root`, `root.1` — только локальные labels, **не UUID субагента**. Для настоящего spawn нужен адаптер текущего task.spawn и явная таблица соответствия; нельзя придумывать UUID по label или копировать harness очередь детей в backend |
| Attempt / lease | `core/models/core.py:AgentRun` (id, attempt_no, lease_id, run_epoch, lease_state, expires_at); `services/leases.py`, `runtime/worker.py` | attempt_id = run_id; attempt_no не ID. Привязка к текущему active_run_id/run_epoch обязательна. RetryTask создаёт retry_of, а не автоматический повтор внешних эффектов |
| Bootstrap / права | `agents/contracts.py:AgentBootstrap`, parse_bootstrap/verify_bootstrap, capabilities | Проверка task/run и server-side capability grants до модели/инструмента; verify_bootstrap само по себе не проверяет owner, epoch, expiry. Bootstrap поддерживает ограниченный набор ролей и adapter names без harness; нельзя тихо добавлять harness в Literal |
| Session / чат | `core/models/royal.py:ChatSession`, `api/routes/royal.py:/sessions`, сообщения/планы | ChatSession UUID не равен task_id/run_id и не равен старому имени директории Session. Нужна явная owner-scoped привязка chat ↔ task ↔ run ↔ runtime journal. Offline session_id задаёт fixture; это не миграция ChatSession |
| Workspace / сервер | Bootstrap workspace_ref, roy_nodes / roy_node_provisioning / services/roy_nodes; harness ServerProfile | Workspace ref и immutable revision должны разрешаться доверенным backend, не путём из браузера. ServerProfile owner/server/key_ref — внутренние labels, не готовый RoyNode DTO/доказательство pin |
| Действия / наблюдаемость | harness Session JSONL/redaction, observability.agent_summaries/agent_events; backend task events, TaskFrame, roy agent events | Сохранить существующие lifecycle parent/role/depth/report. Один owner-scoped журнал/проекция для двух UI, не сырые prompts/tools/secrets; локальные labels до адаптера не выдавать за общий tree |
| Физическая остановка | `runtime/stop_participant.py`, preemption/leases/recovery | C15 — глобальный stop barrier, не готовый per-task cancel ack. Нужно отдельное подтверждение исполнения и освобождения ресурсов, не только terminal TaskSnapshot |

**Архитектурный блокер реального API:** сегодня `services/tasks.cancel_task` отзывает
run и сразу пишет TaskState.cancelled/result_outcome=cancelled, active_run_id=None.
Это логическая отмена, **не доказательство остановки процесса/детей**. Нельзя менять
смысл TaskSnapshot или добавлять `cancel_requested` в TaskState без совместимости.
Нужны согласованные persisted execution acknowledgement/reconciliation и проекция
для обоих UI (включая restart/unknown/degraded). Также нужны binding session/workspace
revision, harness adapter/bootstrap/role/capability mapping и backend spawn semantics.
Это архитектурное решение и, вероятно, миграция; здесь они не выполняются.

## 2. Состояния и fencing

TaskState остаётся WIRE: queued → starting → running; waiting/paused управляются
существующими wait/hold; done/failed/cancelled — terminal. Не заменять их
completed/stopped из harness stub. RunStatus отдельно: starting/running/stopping/
finished/failed/cancelled/lost. LeaseState: active/revoked/expired.

Доставка задания worker несёт task_id, run_id, attempt_no, run_epoch, lease_id,
expiry и **доверенные** owner/server/workspace/session binding, snapshot revision,
capability scope. Модель/браузер не выбирают owner, server, lease, пути или права.
Offline internal Assignment использует текущий CreateTaskPayload и WIRE enums;
он не AgentBootstrap и не сериализуемый HTTP DTO. UUID, положительные epoch/attempt,
цель, роль и server-only путь валидируются. Работа в выделенных серверных workspaces/
sessions, отдельно по owner/task/run. Путь local cfg.workspace не используется.
В offline тестах server filesystem представлен pytest tmp root, не SSH-сервером.

Все сообщения проверяют полный tuple owner/server/task/run/attempt/epoch/lease,
активность и expiry. Дубль одной assignment возвращает прежнее состояние без нового
run_task. Тот же run/lease с другим телом — conflict. Старый epoch/lease/attempt или
неизвестный run — отказ. Новая попытка допустима только после подтверждённого
завершения старой или reconciliation; lost/expired никогда не автоповторяет
неизвестные эффекты. Offline симулятор не планировщик и не бизнес-логика backend.

## 3. Идемпотентность, события и reconnect

Production: owner commands используют существующие command_id, payload hash,
expected_revision и CommandReceipt. Ответ повтору не требует повторного эффекта;
повтор с иным payload — conflict. Agent commands проверяют run lease и epoch.
Exactly-once внешних эффектов не обещается; неизвестный результат — reconciliation.

Offline fake transport хранит только в памяти assignment/run receipt, номер события
и fenced состояние; потеря соединения не уничтожает их. Новый worker с тем же fake
transport видит прежний receipt и не запускает run_task снова. Потеря самого
transport/state **не восстанавливается**, disk persistence/queue здесь отсутствуют.

События: seq, task_id/run_id/session_id, agent label, kind; start/report/parent/role/
depth из существующего JSONL. Redaction выполняет Session, fake transport принимает
только внутренние lifecycle уведомления без raw tool payload/секретов. Read/cursor
проверяет owner и assignment до выдачи; reconnect since_seq возвращает только
события этой попытки. В production нужен backend cursor retention/expiry contract,
UUID-мэппинг детей и idempotent ingestion (run,seq); здесь UI/SSE не подключаются.

## 4. Подтверждённая отмена

cancel requested → RunStatus.stopping, task не выдаётся за физически stopped.
Успешный результат после cancel не может заменить отмену. Ack разрешён только при
совпадающем lease/attempt, после выхода исполнителя и при пустом inventory детей.
До этого requested/unknown остаётся видимым. Затем RunStatus.cancelled и lease
revoked; late complete/heartbeat/events отвергаются. Expiry даёт lost/expired,
**не** cancel ack. Утраченный worker требует reconciliation, не фиктивного stopped.

Offline worker синхронно вызывает run_task только с детерминированной fake моделью
и без network/browser/notifier. В ядре нет общего cooperative cancel token для
прерывания модели и всех child loops: данный этап не обещает их немедленное убийство.
Пока вызов не вернулся, ack отклоняется. Fake inventory позволяет проверить pending
детей; настоящий process/sandbox inventory, graceful/forced stop и durable ack —
следующий адаптер существующего runtime, не функция смены SQLite поля.

## 5. Scope этапа и открытые решения

Реализовать независимо: internal validated assignment, fake transport/worker receipt,
fencing/expiry/cancel acknowledgement/events, reuse run_task на synthetic server
filesystem и фиксированной fake модели. Никаких HTTP endpoints/DB migrations/UI,
живой PG/модели/ключей/сети; existing CLI server refusal сохраняется.

Открыты: custody/enrollment и topology, реальные SSH/rsync/pinning, staging hashes/
activation, upload/download conflicts, полный server management, настоящая изоляция
sandbox/capabilities и shared child UUID mapping. Path checks — локальная гигиена,
не OS isolation и не защита от конкурентного злонамеренного изменения файловой
системы. Границы прототипа не ослабляют перечисленные production требования.

Следующий этап: согласовать persisted binding/ack и harness runtime adapter для
существующего backend, затем отдельно разрешённый изолированный стенд; реальные
transport и паритет UI остаются этапами 4–6 обзора.
