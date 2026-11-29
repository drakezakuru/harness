# SPEC — Hermes Agent (MIT): контракты для независимой реализации

Пакет: `H-HERMES-ROOMS`. Комната: **1 (researcher)**.
Вход: read-only копия 13 модулей Hermes Agent, хэши в `source-manifest.json`.
Статус: **проверенный спек** — каждое утверждение имеет цитату `файл:строка` и
проверяется тестом `tests/test_room1_spec_verification.py`.
Это единственный файл, который получает комната 2. Исходники в спек не входят.

Источник лицензирован MIT (Copyright (c) 2025 Nous Research, `source/LICENSE`).
Спек описывает **наблюдаемые контракты**, а не исходный текст; при переносе в
SwarmDeck сохранить notice «based on Nous Research Hermes Agent (MIT)».

---

## 0. Архитектура ( ARCH )

**ARCH-1. Scoped registry (провайдеры и адаптеры).** Один и тот же механизм:
глобальная карта `name -> provider` плюс per-scope карты, lock, версия/generation
для инвалидации кэша, register с перерегистрацией, snapshot/restore для отката
владения плагину. `ProviderRegistry.__init__` принимает `label`, `provider_cls`,
`logger`, `normalize`, `builtin_names`, `on_builtin_collision`; внутренние поля
`_providers`, `_scoped_providers`, `_generation`, `_scoped_generations`, `_lock`
(`agent/provider_registry.py:27-55`). `register()`: validates тип и непустое имя,
столкновение с builtin вызывает колбэк и **не** регистрирует, перерегистрация
затирает слот и увеличивает generation (`agent/provider_registry.py:71-99`).
`get_provider()` ищет **сначала scope, потом global**, нестроковое имя → `None`
(`:112-121`). `merged()` возвращает копию global + scoped (`:101-106`).
`registry_generation()` → `(global, scoped)` (`:123-127`).
`snapshot_registration()` смотрит **точный слот без fallback** (`:129-132`).
`restore_registration()` — compare-and-restore: возвращает `False`, если текущий
объект в слоте отличается от переданного `current`; при `previous is None` слот
удаляется; generation растёт; пустой scope удаляется (`:134-151`).

**ARCH-2. Реестр платформ и ленивая загрузка.** `PlatformEntry` — dataclass
метаданных адаптера: `name`, `label`, `adapter_factory`, `check_fn` (passive probe),
`validate_config`, `ensure_deps_fn` (active installer), `required_env`, `trusted_inbound`
и др. (`gateway/platform_registry.py:42-121`). Разделение passive/active объяснено:
status-команды не должны ставить SDK, а `create_adapter()` ставит зависимости
ровно перед поднятием платформы (`:58-72`). `PlatformRegistry` хранит global entries
и scoped entries (изоляция по HERMES_HOME), deferred loaders, `_inflight`-события,
contextvar `_loading` для обнаружения рекурсии (`:133-158`). `register()` последний
писатель побеждает и снимает deferred loader (`:310-327`). `get()` запускает
deferred loader и возвращает scoped entry, затем global (`:351-361`).
`create_adapter()`: `check_fn` → при провале `ensure_deps_fn` → `validate_config` →
`adapter_factory`; любое исключение/провал → `None`, adapter не создаётся
(`:396-430`). `is_registered()` считает deferred-платформу зарегистрированной,
чтобы дешёвые проверки не тянули тяжёлый импорт (`:388-394`).

**ARCH-3. Локальный control socket как proof of liveness.** Версия протокола 1,
лимиты 64 KiB запрос / 512 KiB ответ, таймаут 2 c; POSIX `$HOME/gateway.sock`,
при длинном пути — temp-dir socket + pointer-файл; Windows named pipe
(`gateway/control_socket.py:28-64`). Одно соединение = ровно один запрос: одна
JSON-строка в, одна out, затем закрытие (`:1-8`, `:232-250`).
`handle_request_line()` никогда не бросает: неверный verb → `ok:false` +
`supported_verbs`; результат verbs (`identify`, `status`) кладётся в `result`;
ответ всегда содержит `protocol` и опционально `id` (`:201-230`).
`query_gateway_control()` при любом сбое возвращает `None` — вызывающий падает
back к scan layer (`:273-289`). Socket-bind идёт с umask 0177 и chmod 0600
(`:148-168`).

**_TARGET (архитектура, харнесс):** `hermesrooms.registry.ScopedRegistry`,
`hermesrooms.control.ControlSocket`, `hermesrooms.control.query_control`.

---

## 1. Lifecycle сессий ( SESSION )

**SESSION-1. Состояния.** `SubagentState`: PENDING, STARTING, RUNNING, SUCCEEDED,
FAILED, INTERRUPTED, CANCEL_REQUESTED, CANCELLED, UNKNOWN (`agent/subagent_lifecycle.py:36-45`).
Неизменяемые контракты: `SubagentLaunchRequest` (goal/context/role/model/
allowed_toolsets/blocked_tools/working_directory/parent_session_id/
correlation_id/metadata/timeout_seconds) (`:48-60`), `SubagentHandle`
(contract_version/subagent_id/parent_session_id/correlation_id/created_at/
provider/model/role/depth/capability) с `to_dict`/`from_dict` (`:63-84`),
`SubagentStatus`, `SubagentTerminalState`, `SubagentCancelResult`,
`SubagentResult` (с `result_hash`), `SubagentReconnectResult` (`:87-134`).
Границы: goal ≤16000, context ≤32000, metadata ≤8192 байт, результат ≤32000,
retention терминальных записей 3600 с (`:24-29`).

**SESSION-2. Capability-handle и отказ в чужих.** Handle проверяется по каждому полю
`_HANDLE_FIELD_CHECKS` (version строго равенPUBLIC_CONTRACT_VERSION, id непустой,
created_at конечный не-bool и т.д.), затем HMAC-SHA256 capability от
`subagent_id|parent_session_id|created_at:.6f` с процессным секретом, затем
совпадение активного parent session (`:203-215`, `:335-345`, `:392-395`).
Любое несовпадение → `UNKNOWN_HANDLE` / `SubagentLifecycleError`, а не выполнение.

**SESSION-3. Методы сервиса.** `launch()` требует активного parent, проверяет
запрос, уникальный `(parent, correlation_id)`, создаёт запись PENDING и submits
в daemon pool, возвращает handle (`:245-280`). `status()` (`:282-287`),
`wait(timeout)` → `timed_out=True` при TimeoutError (`:289-301`),
`cancel(reason)` → `accepted`/`already_terminal`/`unknown_handle`/`unsupported`
и состояние CANCEL_REQUESTED (`:303-319`), `result()` → NOT_READY/UNKNOWN_HANDLE
до готовности (`:321-326`), `reconnect()` на serialize-handle после рестарта
сообщает `RECONNECT_UNAVAILABLE`, не перезапуская работу (`:328-345`).
`_run()` переводит в RUNNING, отображает status delegate: `interrupted` → CANCELLED (если
был cancel) или INTERRUPTED; `completed` → SUCCEEDED; прочее → FAILED; результат
всегда получает sha256-hash канонического payload без `result_hash` (`:360-390`).

**SESSION-4. Дurable evidence выхода.** Sentinel `<HOME>/state/gateway.lifecycle.json`
(`gateway/lifecycle_ledger.py:39-41`); `record_startup()` читает прошлое состояние
`running` + жив-ли владелец (pid/create_time) → unclean exit evidence с heartbeat и
suspected OOM, пишет diag-строку и WARNING, затем заявляет новый sentinel `phase=running`
(`:156-181`, `:246-295`). `mark_exited()` идемпотентно перезаписывает sentinel только
если он принадлежит этому pid (`:298-318`). `check_state_db_integrity()` → `ok` /
`absent` / первая жалоба `quick_check(1)` (`:222-243`).

**_TARGET:** `hermesrooms.session.{LifecycleService, SubagentState, SubagentHandle,
SubagentLaunchRequest, SubagentResult, LifecycleError}`, `hermesrooms.session.detect_unclean_exit`.

---

## 2. Стриминг ( STREAM )

**STREAM-1. Сигналы и очередь.** Sentinels: `_DONE`, `_NEW_SEGMENT`, `_REOPEN_SEED`,
tuple-виды `(_COMMENTARY,text)`, `(_TOOL_PROGRESS,line)`, `(_FINAL_TEXT,text)`,
`(_FLUSH,Event)`, `(_APPROVAL_BOUNDARY,future,flag)` (`gateway/stream_consumer.py:40-57`).
`on_delta(text)` кладёт текст; `None` = segment break (`on_segment_break()`),
`on_commentary()`, `on_tool_progress()`, `finish(final_text)` кладёт `_FINAL_TEXT`
(если есть) и `_DONE` (`:378-410`, `:527-543`). `flush_pending_sync(timeout)` —
барьер `_FLUSH` с событием, `False` по таймауту (`:412-421`).

**STREAM-2. На одного потребителя — одно сообщение.** `run()` Drain-ит очередь
в `_Tick`, решает edit/frame по `_should_edit`, делает `_push_update`, затем
`_finalize_turn` и выход по `_DONE`; итерация с `await asyncio.sleep(0.05)`
(`:544-617`). `_drain_queue()` останавливается на control-sentinels, но `_FINAL_TEXT`
и tool-progress складываются в состояние (`:653-691`). `_adopt_final_text()` заменяет
накопленный текст авторитетным final, а при split-delivery добавляет только
строгое продолжение префикса (`:693-710`). Курсор добавляется к interim и снимается
на финале (`:824-844`).

**STREAM-3. Редактирование, flood, split.** `StreamConsumerConfig`:
`edit_interval`, `buffer_threshold`, `cursor`, `buffer_only`, `fresh_final_after_seconds`,
`transport`, `chat_type` (`:60-77`). `_should_edit()`: не-interim → всегда;
buffer_only → никогда; native → каждый delta; edit → по интервалу ИЛИ порогу,
но не во время flood backoff; отложить, если буфер похож на silence marker
(`:729-750`). `_MAX_FLOOD_STRIKES=3`; после трёх подряд отказов правки отключаются
и используется send (`:104`, `:739-746`). `_split_first_send()`/'_seal_overflow_heads'
делят слишком длинный ответ на чанки, помечая `_turn_split_delivery` (`:752-823`).

**STREAM-4. Честная сверка доставки.** `delivered_final_matches(final_text)` —
tri-state: `True` если записанный payload (или commentary/сегмент) совпадает;
`False` если payload отличается или split без payload; `None` только для
legacy/ambiguous пути без записи (`_delivery_ambiguous`), когда вызывающий
доверяет флагам (`:330-358`). Успешный finalize-edit не доказательство: сверяется
**контент**, а не флаг (`:305-329`, `:345-358`).

**_TARGET:** `hermesrooms.stream.{StreamConsumer, StreamConfig, SendResult, DONE,
NEW_SEGMENT, FINAL_TEXT, FLUSH, COMMENTARY, TOOL_PROGRESS, APPROVAL_BOUNDARY}`.

---

## 3. Память / skills ( SKILLS )

**SKILLS-1. Обнаружение и кэш.** YAML-наборы в `<HERMES_HOME>/skill-bundles/`;
переопределение директории env-переменной; файлы `*.yaml`/`*.yml` sorted
(`agent/skill_bundles.py:27-35`). Кэш инвалидируется по **максимальному mtime
файлов и самой директории** (mtime директории ловит удаления) (`:38-46`, `:101-106`).
`scan_bundles()` строит `"/slug" -> info`; одинаковые slug — первый по алфавиту,
остальные логируются и пропускаются (`:82-98`).

**SKILLS-2. Устойчивость к битым файлам и валидация.** Битый YAML/не-mapping/отсутствие
`skills` →warning + пропуск, discovery не падает (`:49-79`). Имя из `name` или stem;
`description` по умолчанию `Load N skills as a bundle` (`:63-79`).

**SKILLS-3. Разрешение команды и вызов.** `resolve_bundle_command_key()` применяет
эквивалентность `_` ≡ `-` (Telegram переписывает дефисы) (`:109-111`).
`build_bundle_invocation_message()` возвращает `(message, loaded, missing)` или
`None`; отсутствующие участники пропускаются с заметкой; **disabled-фильтр
применяется повторно на исполнении**, потому что загрузка участников идёт в обход
scan-time фильтра; `platform` ограничивает проверку конкретной платформой в мультиплатформенном gateway
(`:125-160`). `reload_bundles()` → diff `added/removed/unchanged/total` (`:114-117`).

**SKILLS-4. Файловый CRUD.** `save_bundle()` пишет YAML и обновляет кэш;
`FileExistsError` без `overwrite`, `ValueError` на пустое имя/список (`:166-191`);
`delete_bundle()` → `FileNotFoundError` если нет (`:194-201`); `get_bundle()` —
по slug-нормализованному имени (`:204-206`).

**_TARGET:** `hermesrooms.skills.SkillBundleStore` (`scan`, `resolve`, `build_message`,
`reload_diff`, `save`, `delete`, `get`) и `hermesrooms.skills.parse_safe_yaml`.

---

## 4. Инструменты ( TOOLS )

**TOOLS-1. Daemon pool.** Stdlib `ThreadPoolExecutor` регистрирует потоки в
`_threads_queues` и atexit joined их даже после `shutdown(wait=False)` — один
зависший worker блокирует выход интерпретатора. Вариант использует daemon-потоки
и не регистрирует их (внутренний комментарий `tools/daemon_pool.py:1-10`).
`submit()` оборачивает задачу в `copy_context()` и запускает её в контексте
**вызывающего**, а не потока: thread-start context не отслеживает поздние
отправки из других профилей (`:26-36`). `_adjust_thread_count()` — копия CPython
с `daemon=True` и без `_threads_queues`, поддерживает Python 3.14 factory context
(`:38-70`). Назначение: best-effort прерываемая работа, которая не должна держать
процесс; durable-записи — на foreground-потоках с явными join (`:8-10`).

**_TARGET:** `hermesrooms.tools.DaemonPool` (`submit`, `shutdown`, `max_workers`,
daemon-потоки и перенос contextvars).

---

## 5. Оркестрация субагентов ( ORCH )

**ORCH-1. Входные отказы до запуска.** `_REQUEST_REJECTIONS` в порядке проверки:
пустой/слишком длинный goal; context не string или >32000; role только `leaf`/
`orchestrator`; per-launch timeout не поддерживается; `working_directory` не
поддерживается (изолированные task environments); `blocked_tools` не поддерживается
(всегда block unsafe child tools); затем metadata JSON-сериализуемость и ≤8192;
неизвестные toolsets; запрошенные toolsets не должны расширять права родителя
(`agent/subagent_lifecycle.py:217-230`, `:397-416`). `SubagentLifecycleError` —
`ValueError` с человекочитаемой причиной (`:32-34`).

**ORCH-2. Parent binding без утечки.** `bind_subagent_parent()` держит **weakref**
на родителя в `contextvars`: asyncio-Handle/Future снимают snapshot контекста и
переживают turn, сильная ссылка закрепляла бы завершённых детей в куче
(`:164-183`). `get_active_subagent_parent()` возвращает разыменованного родителя
(`:185-188`).

**ORCH-3. Границы результата и идемпотентность.** `_clip()` обрезает строки до
32000; `_run()` classifies delegate status, всегда считает `result_hash`, record
переводит состояние в терминальное и **освобождает агента** (`record.agent=None`),
чтобы не держать объект (`:199-200`, `:360-390`). `cancel()` не отменяет уже
терминальную запись (`:303-319`). Один `correlation_id` на parent — duplication
запрещена (`:253-258`).

**_TARGET:** `hermesrooms.session.LifecycleService` (см. SESSION) плюс
`hermesrooms.session.bind_parent`.

---

## 6. Prompt / mode ( POLICY )

**POLICY-1. Подписанная политика выполнения.** `RoomExecutionPolicy` — frozen
dataclass: `version`, `target_profile`, `enabled_toolsets`, `approval_mode`,
`max_iterations`, `policy_digest` (`gateway/hosted_room_execution_policy.py:12-38`).
`from_mapping()` требует **ровно** множество полей `_POLICY_FIELDS`, версию 1,
валидный identifier профиля, 1..128 toolsets, уникальные и сортированные элементы,
обязательный `bot_room`, `approval_mode ∈ {manual, smart, off}`, `max_iterations`
в `[1, 2^53-1]`; digest = sha256(compact_json(unsigned)) и обязан совпасть
(`:15-65`). Любая ошибка → `RoomExecutionPolicyError`, а не partially принятая
политика.

**POLICY-2. Scope и привязка.** `execution_policy_mapping()` читает конфиг
**обслуживаемого** `target_profile`, а не активного home: иначе политика подписана
для одного профиля, а конфиль/секреты читаются из другого (`:71-110`).
`bind_room_execution_policy()` / `reset_room_execution_policy()` / `current_room_execution_policy()`
— контекстная привязка политики на время хода через ContextVar (`:113-125`).

**_TARGET:** `hermesrooms.policy.{RoomExecutionPolicy, RoomExecutionPolicyError,
bind_policy, reset_policy, current_policy, policy_digest}`.

---

## 7. TG-доставка ( DELIVERY )

**DELIVERY-1. Обязательство доставки и чекпоинты.** state.db, WAL, owner pid +
process start, bounded retention: `record_obligation()` → `pending` до любой
отправки; `mark_attempting()` → `attempting` прямо перед await; `mark_delivered()`
только на `SendResult.success`; `mark_failed()` на определённый отказ
(`gateway/delivery_ledger.py:1-11`, `:270-345`). Crash-семантика: `pending` =
никогда не начиналось → простая retransmission; `attempting` = упало внутри
await → platform MAY have it → повтор с видимым marker; `delivered` → prune
(`:3-9`, `:438-445`). `compute_obligation_id()` = sha256(session_key|message_ref|
content)[:24] — идемпотентный пере-record (`:264-267`).

**DELIVERY-2. Маркеры и backoff.** `RECOVERED_MARKER` (рестарт), `RECONNECTED_MARKER`
(reconnect), `FLOOD_MARKER` (rate limit: часть уже могла уйти) (`:41-50`).
`MAX_ATTEMPTS=3`, stale 24 ч, retention 7 дней, ≤500 строк (`:33-36`).
`is_flood_error()` принимает и канонический `flood_control:<sec>`, и сырой текст
платформы «Flood control exceeded … Retry in N» (`:82-105`). `flood_retry_delay()`
capped 15 мин + 2 c slack (`:126-134`). `retry_not_before()` flood → platform wait;
reconnect-only → сразу; dead target → `None` (не ретраить); затем backoff 30/120 c,
но **никогда не тратит последний бюджетный attempt** (`:151-168`).

**DELIVERY-3. Sweep-ы и владение.** `sweep_recoverable()` захватывает строки
мёртвых владельцев, перештамповывая owner на текущий процесс и инкрементируя
attempts в одной CAS-транзакции (guard по прежнему owner), лимиты по
`deliverable_platforms`/`deliverable_targets`, flood-строки внутри wait только
adopt без тратыAttempt (`:368-446`). `sweep_failed_for_runtime()` — только строки
текущего процесса с точным process-start, по `retry_not_before`, с marker
(`:449-505`). `pending_retries()` — по одному таймеру на `(platform, profile)` с
ранним `not_before` (`:508-534`). Ledger best-effort: `ledger_enabled()` из
`gateway.delivery_ledger`, default on (`:555-564`).

**DELIVERY-4. Авторизация входящих и TG-доставка.** `_is_user_authorized()` —
порядок: trusted upstream → chat-scoped group allowlist → `{PLATFORM}_ALLOW_BOTS`
→ allow-all → role auth → pairing → env/config allowlists → `GATEWAY_ALLOW_ALL_USERS`
→ **default deny**; bot-сообщение дополнительно проходит bot loop guard
(`gateway/authz_mixin.py:614-696`). `_coerce_allow_set()` понимает YAML list,
JSON list literal и comma-separated scalar; `*` = everyone (`:71-82`).
`_get_unauthorized_dm_behavior()` → `pair`/`ignore`/`decline`, по умолчанию `pair`,
но `ignore` при allowlist (не спамить незнакомцев кодом) и для Email (`:698-738`).

**DELIVERY-5. Маршрутизация и readiness.** `ProfileRoute.matches()` — конъюнкция
дискриминаторов; `specificity = 2*guild + 4*chat + 8*thread + 16*user`; `chat_id`
совпадает напрямую или как parent треда; `bot_profile` должен совпадать с ботом,
принявшим сообщение (`gateway/profile_routing.py:55-101`). `parse_profile_routes()`
сортирует most-specific-first, пропускает невалидные (`:133-171`);
`match_route()` возвращает первый совпавший (`:174-185`).
`collect_runtime_readiness()` — только `ok/degraded` + счётчики, **никогда** не
показывает config values, credentials, paths, payloads; проверки state_db,
session_store, config, model, disk (≥90% → degraded), gateway, background_queues
(`gateway/readiness.py:97-119`).

**_TARGET:** `hermesrooms.delivery.{DeliveryLedger, compute_obligation_id,
retry_not_before, is_flood_error, flood_retry_delay, FLOOD_MARKER, RECOVERED_MARKER,
RECONNECTED_MARKER}`, `hermesrooms.authz.{Authorization, BotLoopGuard, coerce_allow_set}`,
`hermesrooms.routing.{ProfileRoute, parse_routes, match_route}`,
`hermesrooms.readiness.collect_readiness`.

---

## Acceptance-сценарии (обязательные для комнаты 2)

Идентификатор сценария → ожидаемый наблюдаемый факт → тест. Тест обязан
проводить реальный вызов, а не проверять `hasattr`.

| ID | Given / When / Then (наблюдение) |
|---|---|
| AC-01 | Есть провайдер `p` в global и scoped. `get("p", scope="a")` возвращает scoped; после `register` generation растёт; `snapshot`+`restore` возвращает старый объект только если слот всё ещё занят текущим (иначе `False`); builtin-колбэк блокирует регистрацию. |
| AC-02 | `create_adapter()` с `check_fn=False`, `ensure_deps_fn=True` вызывает installer и factory; с `check_fn=False`, `ensure_deps_fn=None` возвращает `None`; `validate_config=False` → `None` и factory не зовётся. |
| AC-03 | `ControlSocket` отвечает на `identify`/`status`; неизвестный verb → `ok:false` + `supported_verbs`; слишком большой request → отказ без исключения; `query_control` при отсутствии сокета → `None`. |
| AC-04 | `LifecycleService.launch` с валидным запросом → handle с capability; `status` → PENDING→RUNNING→SUCCEEDED; `result()` до готовности → NOT_READY; `wait(timeout=0.01)` → `timed_out`; `cancel` после результата → `already_terminal`. |
| AC-05 | Поддельный/изменённый handle (другой `created_at`, другой parent, битый `depth`) → `UNKNOWN_HANDLE`, задача **не** запускается; `from_dict` на мусоре → `LifecycleError`. |
| AC-06 | `detect_unclean_exit`: sentinel `phase=running` с мёртвым pid → evidence; живой владелец → `None`; `mark_exited` перезаписывает sentinel, но не трогает чужой. |
| AC-07 | `StreamConsumer`: Три `on_delta` → interim edit с cursor, `finish("final")` → финальный edit без cursor; `delivered_final_matches("final") is True`, для другого текста `False`; `_DONE` завершает `run()`. |
| AC-08 | `on_commentary("x")`, `on_delta("a")`, `on_segment_break()`, `on_delta("b")`, `finish()` → два разных сообщения/сегмента, commentary доставлен отдельно; `flush_pending_sync` дождётся доставки. |
| AC-09 | Три подряд неудачных edit → `edit_supported=False`, дальше используется send; `buffer_only=True` подавляет interim edit; `buffer_threshold` вызывает edit раньше `edit_interval`. |
| AC-10 | `SkillBundleStore.scan()` на директории с валидным bundle и битым файлом → валидный виден, битый пропущен; `resolve("my_bundle")` находит `/my-bundle`; duplicate slug → первый по алфавиту. |
| AC-11 | `build_message()` пропускает disabled и отсутствующие skills и возвращает `(text, loaded, missing)`; `reload_diff()` после добавления файла → `added=[...]`; `save_bundle` без `overwrite` → `FileExistsError`. |
| AC-12 | `DaemonPool.submit` переносит contextvar в рабочий поток; потоки daemon; пул не блокирует выход процесса; max_workers ограничивает число одновременных задач. |
| AC-13 | `RoomExecutionPolicy.from_mapping` с правильным digest принимается; с изменённым полем/отсутствующим `bot_room`/неверной версией → `RoomExecutionPolicyError`; `bind/current/reset` восстанавливают контекст. |
| AC-14 | `DeliveryLedger`: record→pending, attempting, delivered; `compute_obligation_id` идемпотентен; `retry_not_before` flood = timestamp+wait, dead → `None`, последний attempt не тратится; `sweep_recoverable` с живым владельцем не трогает строку, с мёртвым — захватывает с marker. |
| AC-15 | `Authorization`: `*` разрешает, пустой allowlist → default deny, chat-grant работает без user_id, bot loop guard trip блокирует дальше; `unauthorized_dm_behavior` → `ignore` при наличии allowlist. |
| AC-16 | `ProfileRoute` specificity и conjunctive match, самый специфический маршрут побеждает, `bot_profile` несовпадение → нет маршрута; `collect_readiness` → `ok`/`degraded`, только статус/счётчики, без значений конфига. |

Кросс-проверки (не из исходников, из процесса): изоляция входов комнаты 2 —
`rooms/implementer/` содержит только `SPEC.md` (+ manifest), хэш SPEC совпадает с
 комнатой 1; в коде и тестах комнаты 2 нет путей/имён исходников Hermes.
