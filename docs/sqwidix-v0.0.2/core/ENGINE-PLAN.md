# Sqwidix v0.0.2 — план engine-работ: возврат семи функций

**Статус:** проектный план, не реализация. Код не менялся. Baseline проверен по рабочему дереву на 2026-11-30 (HEAD `6cb7182`, дерево содержит несвязанные незакоммиченные изменения).
**Решение:** семь функций ниже возвращаются в scope **v0.0.2**. `SCOPE.md` и `DECISIONS.md` синхронизированы: это **v0.0.2, поздняя фаза**, а не v2 и не v0.1. План не выдаёт ни одну из них за реализованную: пока нет кода и проходящих тестов, статус — «план». Канон сообщений — `../PROTOCOL.md`; единый test manifest — `../PLAN.md §Test manifest`.
**Граница:** только документ. Никаких сервисов, сети, секретов, вызовов модели и правок `harness/` в рамках этой работы.

---

## 0. Резюме и порядок

| ID | Работа | Что есть в коде сейчас | Цель v0.0.2 | Зависит от |
|---|---|---|---|---|
| A | `ask_user` | **нет**: в `ACTIONS` только `jev_ask` и `finish` | действие, очередь ответов, `waiting_user`, safe boundary | G — для реального канала; engine тестируется fake broker |
| B | `stage` | **нет** runtime-объекта; `stage` есть только в `plan_ingest.py` как парсер планов | `stage_start`/`stage_finish`, события, checkpoint, resume со stage N | E (checkpoint v3) |
| C | steer queue | **частично**: серверный `SteerTransport` и `_apply_steers`; локального канала нет | локальная очередь, идемпотентность, safe boundary | G — для внешнего канала; engine — существующий `SteerTransport` |
| D | stop/interrupt + `aborted` | **частично**: кооперативный graceful `stopped`; interrupt нет; явного `aborted` нет | graceful + interrupt, честный `aborted`, SIGTERM/SIGINT | E + `atomic-write` |
| E | checkpoint per write / write-hook | **частично**: атомарный `Session.write_checkpoint`, cadence 10, finish/steer; per-write нет | write-hook + checkpoint до/после `write`, журнал записи | `atomic-write` |
| F | cycle token / ledger | **нет** cycle token; `HandoffStore` — частичная основа; `Budget.cycles` — не то | один цикл на проект, at-least-once ledger, идемпотентный close/stop | — |
| G | sidecar/bridge events | **нет** sidecar-модуля и `cycle.*` в bridge; протокол только в docs | долгоживущий JSONL sidecar, события, `cycle.*`, grant, тесты | F, C (фаза 3); интеграция A/B/D/E — фаза 6 (поздняя) |

**Порядок реализации (каждая фаза заканчивается тестами и rollback-точкой):**

1. Контракты и совместимость: event/command schema, checkpoint v3, feature flags, обновление docs.
2. **F** — cycle token/ledger (фаза 2, фундамент lifecycle, не трогает loop).
3. **C** — локальная очередь steer на существующем `_apply_steers` (фаза 2/3).
4. **G (базовый срез, фаза 3)** — долгоживущий JSONL sidecar и bridge `cycle.*` поверх F и C (graceful stop, `status`, `follow`, `permission`; без A/B/D/E).
5. **Поздняя фаза 6 — E** (write-hook и checkpoint per write, после `atomic-write`) → **D** (stop/interrupt и честный `aborted`) → **B** (stage как группировка шагов/событий) → **A** (`ask_user` и `waiting_user`) → **подключение A/B/D/E к sidecar G**.

**Внешний prerequisite, не входящий в эти семь пунктов:** `atomic-write` из фазы 1 (`tools.py:216-231` сейчас `write_text`, не temp+fsync+rename; `patch.apply_*` тоже `write_text`). Без него E и interrupt-запись не могут честно гарантировать «нет полуфайла». Если `atomic-write` не готов, E/D остаются за gate, а не выдаются за готовые.

---

## 1. Аудит текущего кода (не выдумывать реализованное)

| ID | Факт | Код и тесты |
|---|---|---|
| A | `ACTIONS` содержит 13 действий; `ask_user` нет. `jev_ask` — вопрос к JEV-классификатору, не владельцу. `confirm` — только `Callable[[str,str],bool]` для approval-gate. | `actions.py:25-42`, `loop.py:693-762`, `loop.py:717-721`, `children.py:13-27`, `safety.py:111-136`, `session.py:92-120`, `cli.py:610-742`; `tests/test_jev.py` |
| B | Runtime `stage` нет. `STEP` — только число `self.step`; `checkpoint` — v2 без stage. `plan_ingest._STAGE_RE` парсит markdown-планы и к engine отношения не имеет. | `loop.py:266-275`, `loop.py:655-677`, `loop.py:693-762`, `session.py:18-19`, `plan_ingest.py:45,248-298` |
| C | `SteerTransport` (fetch/applied), `_apply_steers`, `applied_steers`/`unacked_steers` в checkpoint — есть. Применение — в начале `_model_step`, root-only, после tool и до модели; ACK после checkpoint. Локальный `run` transport не передаёт; `/steer` в TUI — серверный клиент. | `loop.py:139-152,214-215,266-275,288-290,472-506,508-579`, `tests/test_events_steer_recovery.py`, `tui/chat_repl.py:503-515` |
| D | Graceful stop есть: `should_stop` опрашивается до шага и перед моделью; `_stopped()` даёт `stop_reason="stopped"`, `partial=True`, exit 1; checkpoint `finished=False`. SIGTERM/SIGINT не перехватываются как штатный сценарий; `KeyboardInterrupt` уходит в death-handoff (`died/unknown`), затем CLI возвращает 130. Interrupt синхронного tool невозможен. | `loop.py:457-470,508-515,546,564,624-630`, `cli.py:693-711`, `handoff.py:94-136`, `tests/test_cooperative_cancel.py`, `tests/test_events_steer_recovery.py` |
| E | `Session.write_checkpoint` пишет через предсказуемый `.tmp` + `fsync` + `os.replace` без `O_EXCL`/`fsync(dir)`, cadence — `checkpoint_every` (10) после шага; плюс finish/steer/серверные дети. Write-hook нет; `LocalPort.write` не атомарный (`tools.py:216-233`); `PreToolUse` (`loop.py:740-741`) не перепроверяет `actions.validate()`/`guard` после `updated_input`. `hooks.py` — 4 внешних hook-события, не checkpoint. | `session.py:92-111`, `loop.py:295-298,676-677,740-741,760-761`, `config.py:51-54`, `tools.py:216-233`, `hooks.py:20-21,122` |
| F | Cycle token/ledger нет. `HandoffStore.claim()`/`_attempt_id`/`handoff.jsonl` — durable-квитанции и защита от двойного запуска, но это handoff сессии, не lifecycle-токен цикла. `Budget.cycles` — счётчик раундов review→fix, не cycle token. | `loop.py:216-221,355-391`, `handoff.py:94-136,259`, `limits.py:78-156`; `tests/test_handoff.py` |
| G | Sidecar-модуля в `harness/src/harness/` нет. `bridge-contract.json` не содержит `cycle.*`; `LocalFolderBridge` умеет preview/upload/download/diff/apply и grants preview/diff/apply. Протокол sidecar описан только в `ARCHITECTURE.md §3`; тест контракта перечисляет текущие операции. | `harness-app/src/shared/bridge-contract.json`, `harness-app/src/main/bridge.ts`, `harness-app/src/main/runner.ts`, `tests/test_desktop_bridge_protocol.py` |

**Что нельзя ломать:** `jev_ask` и JEV-gate; серверный steer и `ServerChildren`; `HandoffStore`-статусы; `SQLiteSession`; `TurnCheckpointStore` (per-turn undo) не должен стать вторым session-checkpoint; `.harness/cycles/<id>/checkpoint.json` не должен появиться — владелец checkpoint один.

---

## 2. Общие контракты для всех работ

### 2.1. Event envelope (sidecar/stdout и ledger)

Один JSON-объект на строку (единый лимит кадра `≤ 64 KiB`). Каноническая схема — `../PROTOCOL.md §2`; поля обязательны, если не помечены `?`:

```json
{"v":1,"event":"stage.started","event_id":"ev-000012","seq":12,"cycle":"c-1","session":"s-1","ts":"2026-11-30T12:00:00.000Z","step":4,"agent":"root","stage_id":"draft","stage":{"id":"draft","index":1,"total":null,"title":"Черновики"}}
```

- `v:1`, `ts` (ISO-8601 UTC), `stage_id` — обязательные поля конверта; `seq` — монотонный номер в ledger цикла (`seq >= 1` для событий цикла; при `resume` продолжается с `last_seq + 1`, а startup-handshake `ready` до команды `start` идёт **вне `EventEnvelope`** без `seq` и `cycle` и не расходует `seq` цикла); `event_id` — стабильный id для дедупликации.
- `cycle`, `session` — обязательны для lifecycle-событий; `step`, `agent`, `stage_id` — где применимо.
- `aborted`/`effect` — только для остановки/прерывания (`stopped`, `step.aborted`, и `effect` в `stop.deferred`; `effect`: `none`, `applied`, `unknown`), в обычных non-terminal событиях не передаются.
- `partial` — только для терминальных/итоговых событий (`stopped`, `finished`, `child.finished`, `error {fatal:true}`); `finished` с `partial=true` никогда не считается успехом.
- Секреты вырезаются до записи (`safety.redact`/`Session._clean`, включая `AgentLoop._brief`), тела файлов, абсолютные пути (кроме `workspace` в `start`) и промпты в события не попадают.

### 2.2. Command envelope (sidecar stdin)

```json
{"v":1,"id":"cmd-7","cmd":"steer","request_id":"r-1","kind":"note","text":"Сейчас только мобильная версия"}
{"v":1,"id":"cmd-8","cmd":"answer","question_id":"q-1","option_id":"A"}
{"v":1,"id":"cmd-9","cmd":"stop","mode":"graceful","target":"cycle"}
{"v":1,"id":"cmd-10","cmd":"status"}
{"v":1,"id":"cmd-11","cmd":"permission","permission_id":"p-1","decision":"allow_once"}
```

- Каждый `id` получает ровно один RPC-ответ `{v:1, id, ok:true|false, cmd, result?|error?}` (без поля `event`/`seq`; в тексте именуются `command.ack` / `command.error`); повтор с тем же `id` — идемпотентен.
- Неизвестная команда/параметр — RPC-ошибка (`ok:false`), не падение sidecar.
- `stop` принимает `mode: "graceful"|"interrupt"`; `answer` — ровно одно из `option_id` **или** `text`, не оба пустых.
- Диагностика — только stderr; stdout — только JSONL.

### 2.3. Состояние цикла

Полный автомат и тотальная таблица переходов — `../PROTOCOL.md §6.1–§6.2` (паттерн ZCode + Hermes; нелегальный переход = `sidecar_protocol`):

```
idle → starting → running → waiting_user / waiting_permission
                    │  ├→ waiting_children
                    │  ├→ stopping → stopped (aborted true|false)
                    │  └→ completed / error / crashed / recovering
```

- `waiting_user` / `waiting_permission` — **не** терминальные состояния: модель не вызывается, ответ применяется на safe boundary.
- `stopped` — не success; `aborted=true` означает, что шаг/запуск реально прерван, `effect` говорит о возможном эффекте. `stopped` без `aborted` — graceful, текущий шаг завершён.
- `completed` — только `finished` с `partial:false` **и** `stop_reason:"finish"`; `error` — провайдер/движок/protocol/child_crash, checkpoint сохраняется.

### 2.4. Владение состоянием

| Данные | Владелец | Файл/каталог |
|---|---|---|
| Checkpoint продолжения | `Session`/`AgentLoop`, один владелец | `<session.dir>/<session>/checkpoint.json` |
| Очередь вопросов | `QuestionStore` | `<session.dir>/<session>/questions.jsonl` (рядом, не второй checkpoint) |
| Очередь/ledger steer | `SteerStore` | `<session.dir>/<session>/steer.jsonl` |
| Write journal | `WriteJournal` | `<session.dir>/<session>/writes.jsonl` |
| Cycle lock (единый для `read_only` и `ask`/`full`) | `CycleRegistry`, sidecar | `<session.dir>/cycles/<folder_token>/active.lock` (постоянный файл, `unlink` запрещён) |
| Cycle token, event ledger, snapshot metadata | `CycleRegistry`/`EventLedger`, sidecar | `<workspace>/.harness/cycles/<cycle_id>/{token.json,events.jsonl,manifest.json}` (в режиме `read_only` — в `<session.dir>/cycles/<folder_token>/<cycle_id>/`, без записи в `workspace`) |
| Межпапочный индекс активных циклов (`global-stop`) | Host supervisor / `CycleRegistry` | `<session.dir>/active-cycles.json` (защищённый отдельным постоянным `active-cycles.lock` + `atomic_write`, единый реестр) |
| Терминальная квитанция | `HandoffStore` | `<session.dir>/<session>/handoff.json{,l}` |

`.harness/cycles/<id>/` **не** содержит `checkpoint.json` и `commands.jsonl` spool; `TurnCheckpointStore` (undo по ходам) — отдельный механизм с containment + atomic write (N7) и не подменяет session-checkpoint.

### 2.5. Safe boundary (единое определение)

1. Модель вернула действие; оно прошло allowlist/approval/JEV/PreToolUse. Если `PreToolUse` вернул `updated_input`, выполняются повторная `actions.validate()` и полный повтор `allowlist → danger_reason → secret_reason → needs_confirmation → confirm → JevGate` (либо `updated_input` запрещается; иначе хук мог бы обойти hard floor/`confirm`/JEV). Сами command-хуки (`hooks.py`) при `OSError`/таймауте работают fail-closed (`allow=False, decision="deny"`), получают очищенный `env` и `start_new_session=True` на POSIX, а проектные хуки требуют trust-подтверждения по `sha256` (ZCode 4.0 + Claude Code).
2. Выполняется ровно один tool-call; для `write` — commit (atomic write) до возврата.
3. Результат превращается в observation (вывод `LocalPort.read`, память и скиллы помечаются/оборачиваются в `<untrusted_content>` с экранированием закрывающих тегов и без `role:"system"`) и записывается в журнал (`_brief()` пропускает параметры через `redact()`); при необходимости — checkpoint.
4. Только на входе обычного следующего `_model_step` (никогда при `final=True` в `_final_turn` и никогда при активном `_stop_requested()`) применяются steer и ответы `ask_user`; затем вызывается модель.
5. `stop` проверяется до шага, перед вызовом модели и в interruptible-точках tool; очередь **никогда** не применяется внутри tool и не обрывает запись.

#### 2.5.1. Контекст, `ReadTracker`, бюджеты вывода и защита от инъекций (фазы 1–2.5)

- **3-слойный промпт-кэш и изоляция субагентов (clean-room Hermes):** `messages[0]` (`role:"system"`) замораживается в побайтно стабильный префикс `stable` (базовый контракт + блок `РОЛЬ (<name>)`); динамическая вставка `memory.render()`/`note_use=True` и `<hidden_prompt>` в `messages[0]` (`loop.py:225-234,584-592`) удаляется, а `context`/`volatile` (`AGENTS.md`, индекс/тело `SKILL.md`, память) выносятся в отдельное сообщение после `messages[0]`. Для `read_only`/независимых субагентов `Shared.memory` отключается.
- **Изоляция `ReadTracker`, двойная инвалидация и stale-read guard (`1..5 core`: фазы 1/2.5; clean-room Flecten + ZCode 4.0):** вместо общего `Shared.read_tracker` (`loop.py:179,249`) и ключа `resolve()` в `code_search.py:328-368` трекер хранит `(agent_id, context_epoch, rel_path) -> {base_sha256, st_mtime_ns, st_size, full_read}` (усечённые по `resultBudget` чтения помечаются `full_read=false` и не кэшируются). Для полной перезаписи `write` требуется `full_read=true`; для `patch` (против дедлока на больших файлах > `resultBudget.maxBytes`) допускается untruncated `offset/limit`-срез, покрывающий область правки, с проверкой `base_sha256`. Перед любым `write`/`patch` (кроме создания нового файла) stale-read guard через `dir_fd`+`O_NOFOLLOW` сверяет `sha256` **сырых байтов** (без `errors="replace"`/`\n`-нормализации в `LocalPort.read` и `ReadTracker`) на диске с `tracked.base_sha256` (ловит внешнюю правку в ту же секунду с тем же `st_size`), иначе — `StaleReadError` с требованием перечитать файл. Двойная инвалидация: своя запись (`LocalPort.write`, `patch.apply_*`, `rollback`) немедленно обновляет/инвалидирует затронутые ключи (из `WriteReceipt.result_sha256`); **`plan.approve` (`Plan-before-Edit`) сбрасывает pre-plan кэш `ReadTracker` и выполняется строго при `state == "waiting_plan" && permission != "read_only"`**; `VerificationRunner` инкрементирует `fs_epoch` (полная инвалидация workspace-чтений); любое `_compact()`, затирание `CLEARED` (`loop.py:308-311`) и `restore()` повышают `context_epoch`; на `resume` трекер пуст. В параллельном батче обновление `ReadTracker` выполняется на барьере в исходном порядке (не из рабочих потоков, не при `timeoutMs` и не при truncation). Локальный поиск `code_search` (`AST + BM25`, `1..5 core`) работает через `dir_fd`+`O_NOFOLLOW`+`secret_paths`+`redact()`+`untrusted()`, позволяя запрашивать точные диапазоны строк без перерасхода бюджета.
- **Анти-инъекционные границы:** `LocalPort.read` (`tools.py:214`), `search_files` (`tools.py:247`), `code_search`, вывод `VerificationRunner`, артефакты `web_fetch` (`tools.py:177`), `AGENTS.md`, тело `SKILL.md` (без frontmatter/`allowed-tools`), память и консолидированные `findings` (перед `implementer`) оборачиваются в экранированный `<untrusted_content>` (с экранированием закрывающего `</untrusted_content>`) вне `role:"system"`. `AGENTS.md` и `SKILL.md` читаются через `O_NOFOLLOW`-containment, `redact()` и проверку `sha256` (в `skills_marketplace.py` `sha256` обязателен, cross-origin `entry.url` запрещён; `allowed-tools` в `SKILL.md` не считается ограничением). Единый `redact()` (включая PEM, JWT, `Basic`/`Cookie`, URI-userinfo и `HARNESS_OWNER_PASSWORD`) выполняется по полному буферу до записи артефакта (`O_EXCL`+`0600`) и до нарезки `tail/head`.
- **Паспорт инструментов (`ToolPassport`), барьерный планировщик батчей и `resultBudget` (`1..5 core`: фазы 1, 2.5, 3; clean-room ZCode 4.0 + deepseek-harness):** каждое действие в `ACTIONS` (единый реестр без JS-REPL и теневых алиасов) получает паспорт: `readOnly`, `destructive`, `concurrentSafe`, `riskLevel` (`low|medium|high`), `resultBudget` (`{strategy: head|tail|head_tail, maxBytes}`), `timeoutMs`. Host-поля (`timeoutMs`, `riskLevel`, `concurrentSafe`, `present*`) остаются строго на стороне хоста и не уходят в модель. Планировщик группирует смежные `readOnly && concurrentSafe` вызовы в ограниченный параллельный пул, а перед любым `destructive || !concurrentSafe` (`write/patch/spawn/verify_run`) ставит барьер: строго последовательное исполнение с проверкой `CancelToken` между вызовами, запретом `write` при живом недренированном reader-потоке после `timeoutMs` (fail-closed) и фиксацией observations в исходном порядке. Оверфлоу `resultBudget` (head-biased для `read`/`search_files`/`code_search`, tail-biased для логов/потоков) уходит в `<session>/artifacts/<artifact_id>` с возвратом `artifact_id` без абсолютных путей хоста; `PostToolUse.additional_context` (`loop.py:751-752`) пропускается через тот же `_budget` и `untrusted()`.

#### 2.5.2. Групповая микрокомпакция `keep-5` и обработка `prompt_too_long` (фазы 1–2)

- **Защита типизированных сообщений:** `_compact()` (`loop.py:304-322`) не затирает `[УКАЗАНИЯ ВЛАДЕЛЬЦА]` (`steer`), `restore()` и закреплённый `preservedSegment`.
- **Удаление целыми парами:** очистка старых выводов удаляет элементы целыми группами `(assistant action + observation)`, сохраняя последние `5` групп (вместо нечётного `keep_recent=5` одиночных сообщений в `compaction.py:46-47` и `loop.py:318`), затем сбрасывает `ReadTracker` (`context_epoch` + 1).
- **Токенный порог и анти-зацикливание (clean-room ZCode 4.0 + Hermes):** порог запуска оценивается в токенах с резервом под ответ модели (а не только `100_000` символов в `config.py:75`), `summary_msg` (`compaction.py:57-60`) ограничивается по размеру, а при неэффективном сжатии включается cooldown, исключающий бесконечный цикл `_compact()` на каждом шаге (`loop.py:666`).
- **Реактивный ретрай `prompt_too_long`, Provider Failover, Backoff+Jitter и Circuit Breaker (`[Фаза: 0.5 fake | 1..5 core (3–5) | 6 late (ask_user-выбор)]`):**
  - При `HTTP 400/413` `model.py:94-98` читает тело ответа провайдера; при `prompt_too_long` цикл вызывает подключённую в `loop.py:544-548` аварийную `keep-5` микрокомпакцию (с сохранением `stable` + `context` и без потери ограничений) и 1–2 повтора вместо немедленного `model_error`. `401`/`403`/`400` schema не ретраятся.
  - Retryable `429`/`Retry-After`/`5xx`/сетевые сбои: до 3 попыток (`exponential backoff + full jitter`), ограниченных `min(ModelConfig.timeout, remaining_deadline, MAX_RETRY_WAIT_S)` с событием `provider.retry` (`attempt 1..3`, без секретов). Если `Retry-After` > остатка `deadline` или сработал `budget fuse` — немедленный checkpoint без сна.
  - Per-sidecar circuit breaker (`closed → open → half_open` после K подряд `429`/`5xx` на cooldown; не входит в gate фазы 1) эмитит `error {code:"provider_circuit_open"}`.
  - Фикс `FallbackModel` (`model.py:207`) и цен `0.0` (`config.py:30-31`): убрать sticky-переключение `self._active`; цена `0.0` считается `Not tracked`. Авто-fallback разрешён **только** из `app-data` `fallback_models[]` (`Settings → Model`, не `harness.toml` `N2`), с `provider.fallback` и записью `models_used[]` только в `finished`/`stopped`/`cycle.status` (не в `step`). Авто-fallback запрещён fail-closed при цене `Not tracked`, росте цены вне allowlist, `permission:"read_only"` или меньшем окне без `Context Window Guard`. Без одобренного fallback — checkpoint + `CycleState="error"` (`model_error`, `partial:true`, без `paused` и без тихого падения в `fake-core`). Локальный provider endpoint (`N5`) разрешён только из `app-data` (`confirmation:"native"`), loopback-only, с запретом HTTP-редиректов в `HttpModel._complete` (`model.py:82`), изолированно от `network_gate`. Интерактивный выбор модели — `6 late` (`ask_user`).

#### 2.5.3. Права ролей/детей, `max_turns` и `finish.report` (фазы 2–2.5)

- **Фикс обхода `read_only`/вложенности, `HookEngine` и `cli --role`:** `cli.py:176,701,1225` передаёт и сохраняет валидированную роль в `run_task()`/`resume_task()`; в `loop.py:838` `{"spawn","wait_children"}` добавляются только при `role.can_spawn is True and not role.read_only`; `ServerChildren.spawn` (`server_children.py:113,126-151`) применяет `parent_rights`/`allow_write`; `READ_ONLY_TOOLS = {"read","search_files","skill_view","code_search","wait_children"}` (без `write`/`browser_*`/`web_*` и с запретом MCP по `D29`). `HookEngine` (`hooks.py:126,201-212`) изолируется per-`agent_id`/lock, чтобы дочерние циклы не сбрасывали и не ломали счётчик `_consecutive_stop_blocks` родителя.
- **`max_turns` и приоритет моделей:** `RoleSpec.max_turns` передаётся в `Limits.steps` внутри `_run_child`/`_build` и `ChildTransport.spawn` (убрав запрет `"steps"` в `limits.py:61-75` и добавив `limits` в `server_children.py:126`), `_final_turn` учитывается в лимите шагов, а `"steps"` включается в `QUIET_REASONS` (`loop.py:73`) со статусом `partial=true` (на wire `stop_reason="budget_exceeded"` по `PROTOCOL.md §6.2`) без breakage-репорта. `mini_route` (`loop.py:189-191,842-843`) заменяется единым резолвером `per-invocation > role > project > main` с валидацией по списку моделей проекта в `config.py`. `max_children` (`children.py:72,111`) приводится к per-batch счётчику. В `SubagentRegistry` разделяются права root-оркестратора `lead` (`spawnable: false`, `can_spawn: true` на root) и запрет вложенности у всех детей (`depth >= 1`, `can_spawn: false`).
- **`finish.report` и `ChildReport` (clean-room deepseek-harness):** в `actions.validate` для `finish` принимается `str | dict` (сериализуя `dict` в JSON-строку, без `str(dict)`), `report` проходит единый `redact()` и при `> 48 KiB` выносится в артефакт (потолок кадра `64 KiB`); отдельное поле `report` добавляется в `Report` (`loop.py:125,716`), `ChildReport` (`children.py:30-35`) и `wait_children`/`ChildOutcome`, не затираясь через `limitations`.

### 2.6. Checkpoint schema v3

`Session.CHECKPOINT_VERSION = 3`; `READABLE_VERSIONS = (1, 2, 3)`.

Добавляются поля (все опциональны для чтения старых версий):

- `role`, `permission_mode`, `allowed_tools` — фиксируют и валидируют роль (безопасный fallback при отсутствии — `"researcher"`, не `"lead"`) и права для `resume_task`;
- `stage`: `{id,index,title,status,started_step}` — текущий/последний stage;
- `stages`: история `{id,index,title,status,started_step,finished_step,summary}` (ограничить, например, 100);
- `pending_questions`: список id;
- `write_seq`: последний номер write journal;
- `last_checkpoint_reason`: `step|finish|steer|write_before|write_after|close|resume`;
- `aborted`, `abort_effect`, `aborted_step`.

Старые v1/v2 читаются как раньше; v3 обязателен для stage. Тест `test_server_children_recovery.py` сейчас ожидает отказ для `version:3` — его нужно обновить: v3 принимается, неизвестной остаётся, например, 9.

---

## 3. A. `ask_user` — вопрос владельцу

### 3.1. Контракт действия

```json
{"action":"ask_user","params":{"id":"scope-1","text":"Какой вариант?",
 "options":[{"id":"a","label":"A"},{"id":"b","label":"B","description":"опция B"}],"default":"a","why":"нужно выбрать до правки","branch":"main"}}
```

- `ActionSpec("ask_user", ("id","text"), ("options","default","why","branch"), handler="loop")`.
- `id`: `[A-Za-z0-9_-]{1,64}`, уникален в пределах цикла и становится wire `question_id`; повтор с тем же id и тем же payload — идемпотентен, с другим payload — `ProtocolError`.
- `text`: 1..2000 символов; `options` — 2–4 объекта `{id,label,description?}`, `id` уникален, `label` 1..200; `default` — id опции и обязан входить в `options`, но никогда не отправляется сам; `why` — 0..500, короткая причина.
- `branch` — только для зависимой ветки; в v0.0.2 допускается `main`, остальные значения валидируются, но параллельный scheduler не обещается.

### 3.2. Не путать с `jev_ask`

- `jev_ask` — вопрос к JEV-классификатору (`loop.py:717-721`, `jev.py`), ответ — `p_no`, влияние на gate.
- `ask_user` — вопрос **владельцу**, ответ — вариант/свободный текст, событие `question`, состояние `waiting_user`.
- Это разные actions, разные handlers, разные события и тесты. Нельзя реализовать `ask_user` через `jev_ask` или `confirm`.
- Approval-gate (`confirm`) остаётся bool-подтверждением опасного действия и не становится карточкой вопроса.

### 3.3. Изменения engine

| Файл/функция | Изменение |
|---|---|
| `actions.py` | новый `ActionSpec`; валидация id/text/options/default/branch в `validate()` |
| `harness/questions.py` (новый) | `Question` dataclass, `QuestionStore`: `ask()` (идемпотентно), `answer()` (идемпотентно), `pending()`, `get()`, `append` в `questions.jsonl` с lock/fsync; redaction до записи |
| `loop.py:Shared` | `questions: QuestionStore` опционально (`None` — канала нет); создаётся в `_build` из `session.dir`; у ребёнка — тот же store, но право спрашивать проверяется отдельно |
| `loop.py:_execute` | ветка `ask_user` до `danger/secret`: проверка права (root и роль), создание вопроса, событие `question`, ожидание ответа, событие `question.answered`, observation с ответом; никакого tool-call |
| `loop.py:state/restore` | `pending_questions`, текущий вопрос; при resume pending-вопросы пере-эмитятся, уже отвеченные не дублируются |
| `loop.py:system_prompt` | явно различать `ask_user` и `jev_ask`; `can_ask_user=false` для ролей-критиков |
| `children.py` | `ALWAYS` **не** расширять; `ask_user` добавляется в allowed только root в `_build` **и только если `role.can_ask_user is True`** (проверяется как floor и на root-запусках `cli --role` / `cycle.start`), а `_execute` дополнительно требует `is_root`; критики/ревьюеры не получают действие |
| `safety.py` | `secret_reason`/`redact` применяются к тексту вопроса до записи; вопрос не обходит hard floor и approval следующего действия |
| `session.py` | `describe_step` для `question`/`question.answered`; при необходимости публичные методы записи вопросов (или их даёт `QuestionStore`) |
| `cli.py` | headless `run` без question-broker: действие возвращает observation «канал вопросов недоступен», запуск не падает; sidecar/chat дают broker |
| `sidecar.py` | команда `answer`, события `question`, `question.answered`; `status.waiting_on="question"` |

### 3.4. Семантика очереди и `waiting_user`

1. `ask_user` выполняется только на safe boundary: tool не выполняется, запись не начинается.
2. Вопрос сохраняется в `questions.jsonl` и в checkpoint (`pending_questions`) **до** публикации события.
3. Если ответ уже в store (успел прийти), он применяется сразу; иначе цикл входит в `waiting_user` и ждёт ответа/остановки.
4. Если у root есть уже поставленные в очередь локальные дети, поток ожидания `waiting_user` **не** блокируется синхронным `wait_children` (иначе worker thread зависнет и перестанет обрабатывать `answer`/`stop`/`status`). Независимые уже запущенные проверки продолжаются асинхронно/дренируются без блокировки канала команд, а новые независимые проверки во время ожидания не запускаются (честная граница v0.0.2, не полный branch-scheduler).
5. `stop`/close будит ожидание: вопрос остаётся `pending`, запуск завершается `stopped` с `aborted=true`/`effect="none"`; resume пере-эмитит `question`, ответ идемпотентен.
6. Ответ не отменяет `danger/secret`: следующее опасное действие всё равно проходит approval/JEV/PreToolUse.

### 3.5. Тесты (планируемые)

`harness/tests/test_ask_user_contract.py` и `test_ask_user_queue.py` `(alias test_ask_user.py)`:

- schema: нет id/text, 1 или 5 options, default вне options → `ProtocolError`;
- duplicate id same payload → одна запись/одно событие; другой payload → ошибка;
- ответ вариантом и свободным текстом; повтор `answer` не дублирует;
- событие `question` → `waiting_user` → `question.answered`; модель не вызывается до ответа;
- уже запущенный ребёнок завершается, вопрос его не убивает; критик/child не может вызвать `ask_user`;
- close/cancel сохраняет pending, resume пере-эмитит без потери; secret в text вырезан;
- `jev_ask` продолжает работать отдельно; approval после ответа не обходится.

Обновить: `test_prompt_mode.py`/`test_jev.py` (различие действий), `test_port_surface.py` (handler loop, не порт).

### 3.6. Acceptance

- В `ACTIONS` есть `ask_user`; `jev_ask` не изменился.
- Ни один сценарий не выдаёт вопрос за approval и не вызывает модель, пока нет ответа.
- `waiting_user` виден в sidecar `status`/событиях; pending переживает close и resume.
- Критик/ревьюер не может задать вопрос; секреты не попадают в `questions.jsonl`/события.
- Все новые тесты зелёные; старые JEV/approval/children тесты не сломаны.

### 3.7. Риски

- Блокирующее ожидание может «повесить» headless-запуск без broker — закрыть явным отказом действия, не deadlock.
- Дублирование вопроса при resume/reconnect — лечится store+idempotency, тест обязателен.
- Соблазн переиспользовать `confirm`/`jev_ask` — запрещено контрактом; ревьюер должен проверить имена и события.
- `can_ask_user` пока не существует в ролях; вводить его одновременно с A, иначе критики получат действие.

---

## 4. B. `stage` — явная группировка шагов/событий

### 4.1. Контракт действий

```json
{"action":"stage_start","params":{"id":"draft","title":"Черновики при переходах","goal":"не терять текст"}}
{"action":"stage_finish","params":{"id":"draft","summary":"черновики сохраняются","status":"done"}}
```

- `ActionSpec("stage_start", ("id","title"), ("goal",), handler="loop")`.
- `ActionSpec("stage_finish", ("id","summary"), ("status",), handler="loop")`; `status`: `done|failed|partial|aborted|skipped`; wire `done` → UI-label `passed`.
- Один открытый stage на агента; повторный `stage_start` с тем же id и payload идемпотентен; другой открытый stage или finish неизвестного id — `ProtocolError`.
- Stage — **группировка**, не единица прав/бюджета и не отдельный checkpoint. Он не заменяет `step`, `checkpoint_every` и не создаёт второй файл состояния. Если total плана неизвестен, `total:null`, и UI показывает `Этап N` без `/M`.

### 4.2. Данные и события

`harness/stages.py` (новый): `Stage(id,index,total,title,goal,status,started_step,finished_step,summary)` (`total: int|None`); `StageTracker` с `start/finish/current/history/restore`, монотонным `index` и проверкой одного открытого stage.

`loop.py`:

- `self.stages = StageTracker()`; `state()` добавляет `stage`/`stages`; `_checkpoint` пишет их; `restore()` читает v3, для v1/v2 — `stage=None`.
- каждый `_done_step`/`_aborted_step` получает `stage_id`, `stage_index`; `describe_step` показывает `этап N`.
- `_execute` для `stage_start/finish`: проверить `is_root` (в v0.0.2 stage root-only; `_build` добавляет действия в allowed только root, `ALWAYS` не расширять), обновить tracker, записать step-событие `stage_started/stage_finished`, отдать observation, checkpoint на finish; tool не вызывается.

События sidecar (полный конверт `PROTOCOL.md §2, §5`):

```json
{"v":1,"event":"stage.started","event_id":"ev-10","seq":10,"cycle":"c-1","session":"s-1","ts":"2026-11-30T12:00:00.000Z","step":4,"agent":"root","stage_id":"draft","stage":{"id":"draft","index":1,"total":null,"title":"..."}}
{"v":1,"event":"stage.finished","event_id":"ev-15","seq":15,"cycle":"c-1","session":"s-1","ts":"2026-11-30T12:05:00.000Z","step":9,"agent":"root","stage_id":"draft","stage":{"id":"draft","index":1,"total":null},"status":"done","summary":"...","evidence":[],"not_checked":[],"files":[]}
```

### 4.3. Resume со stage N

- Checkpoint v3 хранит `stage.index` и `stage.id`; `resume_task` восстанавливает `stage N`, нумерация шагов продолжается, stage не начинается заново.
- Sidecar/CLI отдаёт `cycle.resumed {from_step, stage:{id,index}}`; повторного `stage.started` с новым index для уже открытого этапа нет (дополнительного поля `resumed` на `stage.started` нет).
- Если checkpoint старый (v1/v2), stage отсутствует: resume работает, UI/JSONL показывает `шаг N`, не выдумывает `этап N/M`.
- Ручной `--stage N` в v0.0.2 не добавляется: прыжок назад/вперёд исказил бы историю; только восстановление сохранённого stage.

### 4.4. Тесты

`harness/tests/test_stage_events.py` `(alias test_stage.py)`:

- start/finish, порядок index, события и step-записи с `stage_id`;
- повтор start/finish идемпотентен; два открытых stage/неизвестный finish → ошибка;
- checkpoint v3 round-trip; v1/v2 resume без stage; resume открытого stage возвращает N и не сбрасывает step;
- child не может создавать stage (root-only в v0.0.2); stage не меняет права/бюджет;
- `map_event`/CLI JSONL отдаёт `stage.*`.

Обновить: `test_resume.py`, `test_server_children_recovery.py` (version 3), `test_cli_full.py` при необходимости.

### 4.5. Acceptance

- Stage существует как явная группировка: start/finish, стабильный id/index, step-записи привязаны к stage.
- Resume восстанавливает stage N и не создаёт «фантомный» stage; старые checkpoint читаются.
- `stage` не используется как разрешение, бюджет или checkpoint; `plan_ingest` не затронут.
- UI может группировать шаги по событиям, но не обязана показывать N/M, если stage нет.

### 4.6. Риски

- Модель начнёт использовать stage как «шаг» и плодить пустые этапы — ограничение/валидация и prompt.
- v3 ломает тест, ожидающий отказ для version 3; обновить явно.
- Длинная история stages раздувает checkpoint — лимит и/или только текущий + последние N.

---

## 5. C. Steer queue на безопасной границе

### 5.1. Что переиспользуется

`SteerTransport` (`fetch`/`applied`), `SteerItem(override_id, kind="steer"|"goal", text)`, `_apply_steers` (`loop.py:472-506`) уже реализуют правильную последовательность: fetch → вставка в сообщения → checkpoint → ACK. Применение только root, в начале `_model_step`, после tool. Это и есть safe boundary; менять её нельзя.

### 5.2. Чего не хватает

- Локального `SteerTransport`: sidecar/локальный чат не передаёт transport, поэтому `_apply_steers` ничего не делает.
- Durable-очереди до применения: сейчас серверный транспорт отвечает за доставку; для локального нужен файл/очередь с idempotency.
- События `steer.applied` и `status.pending_steers` для UI.
- Проверки, что steer не применяется внутри tool/записи.

### 5.3. Изменения

| Файл/функция | Изменение |
|---|---|
| `harness/steer.py` (новый) | `SteerStore`/`LocalSteerTransport`: `submit(id, kind, text)` с mutex-lock между reader/loop потоками, лимитом очереди (32; сверх — `steer_queue_full`), проверкой обрыва строки без `\n` при чтении и `fsync(steer.jsonl)` **до** ответа `steer.accepted`; дедуп по `override_id` с проверкой `(kind, text)` (durable индекс в `steer.jsonl`, без вытеснения из-за `MAX_APPLIED_IDS=500`); `fetch()`, `applied(ids)` durable (`fsync`) |
| `loop.py:_apply_steers` | сохранить порядок; **не вызывать** при `final=True` (`_final_turn`) и при активном `_stop_requested()` (паттерн ZCode 4.0 + Hermes: дренаж строго до обычного шага модели); при сбое `_checkpoint()` не оставлять `_applied_steers` мутированными в памяти; добавить `stage_id`, событие `steer.applied`, запись `steer_queued`/`steer_in_context`; не вызывать из `_execute` и не внутри `call()` |
| `loop.py:Shared/Deps` | `steer` уже есть; sidecar создаёт `LocalSteerTransport`, `run`/`chat` могут передать его для тестов/интерактива |
| `sidecar.py` | команда `steer` с wire `request_id`/`kind:"note"\|"goal"` (маппится во внутренний `SteerItem.override_id`/`kind`); root-only в v0.0.2; события `steer.accepted` при постановке и `steer.applied` после применения |
| `tui/chat_repl.py` | локальный `/steer` использовать `LocalSteerTransport`, а не серверный клиент; серверный путь не ломать |
| `safety.py` | `redact` текста до записи; steer не обходит approval/JEV следующего действия |

Идемпотентность и границы:

- `override_id` (`request_id`) — ключ; повтор `submit` с тем же id и теми же `(kind, text)` возвращает существующий элемент; другой `kind` или `text` с тем же id — `command.error` (`invalid_request`).
- Лимит активной очереди — 32 элемента; при переполнении `submit` возвращает `steer_queue_full` (без потери уже записанных элементов).
- `fetch` фиксирует доставку этому запуску; `applied` вызывается только после успешного `_checkpoint()` (при сбое `_checkpoint()` память `_applied_steers` откатывается); повтор безопасен.
- Crash после checkpoint до ACK: id уже в durable-индексе `steer.jsonl`/`applied_steers`, повторно в сообщения не вставляется, ACK повторяется (существующая семантика).
- На `_final_turn()` (`final=True`) и при `_stop_requested()` очередь `steer` не дренируется — новый `goal` не может перезаписать `self.goal` без шанса на исполнение и не вызывает `steer.applied` без хода модели.

### 5.4. Тесты

`harness/tests/test_steer_queue.py`:

- steer во время медленного `write`/`read` не появляется в сообщениях, пока tool не вернулся; следующий вызов модели видит `[УКАЗАНИЯ ВЛАДЕЛЬЦА]`;
- запись не обрывается, observation/write journal целы;
- duplicate override id не дублирует; другой payload → ошибка;
- checkpoint до ACK; сбой ACK повторяется без повторного применения;
- `stop` с неприменённым steer: очередь сохраняется/помечается, resume не теряет;
- `goal` меняет цель только явным `kind="goal"`, не тихо.

Обновить `test_events_steer_recovery.py` (событие/идемпотентность), `test_port_surface.py` при изменении wrapper.

### 5.5. Acceptance

- Локальный CLI/sidecar может передать steer, и он применяется только на границе шага.
- Нет пути, где steer вставляется в середину tool или обрывает atomic write.
- Дубликаты и crash между checkpoint/ACK не теряют и не повторяют указание.
- Серверный steer и `test_events_steer_recovery.py` остаются зелёными.

### 5.6. Риски

- Очередь в памяти без fsync потеряет steer при kill -9 — поэтому файл+fsync.
- `goal`-steer может менять цель без подтверждения — UI должен явно предлагать «Сменить цель», иначе kind=steer.
- Steer, пришедший во время `waiting_user`, не должен пробуждать вопрос; он применяется после ответа.

---

## 6. D. Graceful stop и interrupt с честным `aborted`

### 6.1. Два режима

| Режим | Поведение | Итог |
|---|---|---|
| `graceful` | Флаг stop; текущий tool дорабатывает; новые шаги/модель не начинаются; checkpoint; выход | `stop_reason="stopped"`, `partial=true`, `aborted=false`, `effect="none"` |
| `interrupt` | Cancel token; tool прерывается в объявленной interruptible-точке; если tool не прерываем — `stop.deferred`, доработка, затем остановка | `stop_reason="stopped"`, `partial=true`, `aborted=true`, `effect` = `none`, `applied` или `unknown` |

`stop_after_model` (`loop.py:805`) остаётся CLI-флагом: после ответа модели действие не выполняется.

### 6.2. Изменения

| Файл/функция | Изменение |
|---|---|
| `harness/stop.py` (новый) | `CancelToken` (`request(mode)`, `is_set`, `reason`, `effect`, `deadline`), `StopMode`; потокобезопасный |
| `loop.py:Deps/Shared` | опциональный `cancel: CancelToken`; `_stop_requested` учитывает токен; `_stopped`/`_aborted_report`; `Report` получает `aborted`, `abort_effect`, `aborted_step` |
| `loop.py:_execute` | до `call()` проверить токен; после `call()` — если aborted, не делать `_done_step`, а `_aborted_step`; для mutating tool эффект `applied` или `unknown`; не фабриковать observation |
| `loop.py:_run_session` | `KeyboardInterrupt` — штатный `aborted`-отчёт и передача управления в CLI/TUI для `EXIT_INTERRUPTED=130` (`cli.py:707-711`) и двойного Ctrl-C (`chat_repl.py:297`), не death-handoff; `SystemExit`/прочие BaseException — как раньше |
| `tools.py:LocalPort` | optional `cancel`; проверки в `read` (порциями), `search_files` (между файлами), `write` — до `os.replace` после atomic-write; web/browser — до/после вызова, без убийства потока |
| `port.py:JournalingPort` | optional cancel; после возврата inner call при aborted не писать успешный `ok` |
| `cli.py` | установить обработчики SIGINT/SIGTERM на время `run`; первый — graceful, второй — interrupt/exit; **сохранить `EXIT_INTERRUPTED=130`** для Ctrl-C; сообщение «сессия сохранена» |
| `handoff.py` | `status_for_stop("stopped")` → `TerminalStatus.stopped` (`waiting_user` в `TerminalStatus` **не** добавляется); в evidence `aborted`, `effect`; не выдавать unknown за completed |
| `sidecar.py` | `stop(mode)`, `stop.deferred`, `stopped` с `aborted/effect` (код выхода `stopped` в CLI — **1**, `EXIT_INTERRUPTED=130` для Ctrl-C); close stdin/SIGTERM — graceful; при `stop.deferred` host отменяет короткий `interrupt_grace_ms` (2000 мс) и переходит на единый graceful-budget (5000 мс на close с kill `-pgid` **до** `app.exit(0)`); SIGKILL — последний checkpoint |

### 6.3. Классификация tool (v0.0.2)

- **Interruptible:** `read`, `search_files`, `code_search`, `web_search`, `web_fetch`, `browser_open/click/type/screenshot` (между операциями/по таймауту), `wait_children` — только кооперативно, дети завершают текущий tool (на POSIX подпроцессы `children`/`hooks`/sidecar изолируются в process group: `detached:true` + kill `-pgid` в Node, `process_group(0)` + `stderr_task.abort()` в Rust, `start_new_session=True` в `hooks.py`).
- **Interruptible только до commit:** `write`, `patch.apply_*` — после `atomic-write`; interrupt до `os.replace` = `effect="none"`, после = шаг завершён, `effect="applied"`.
- **Non-interruptible:** `spawn`, синхронные внешние вызовы без таймаута; sidecar обязан сказать `stop.deferred`, а host — отменить 2s `interrupt_grace_ms` и перейти на graceful-ожидание, не притворяясь, что прервал и не убивая процесс `SIGKILL` как `crashed`.
- **Безопасный `VerificationRunner` (`verify_run`) — `1..5 core` (фазы 1/3/4) | `6 late` (`interrupt`):**
  - *Права и защита от RCE:* `verify_run` строго запрещён в `read_only` и до `plan.approve` (`Plan-before-Edit`); модель передаёт только `check_id` из закрытого allowlist `verification_policy` (без произвольных `args`/`cwd`/`env`), `sha256` trust-gate политики хранится в app-data хоста (не в workspace, пока N2 `OPEN`); `secret_reason`/`danger_reason` покрывают новые action types (`verify_run`, `patch`, `code_search`).
  - *Изоляция процесса и очистка:* `shell=False`, `env_clear()` + allowlist; на POSIX — `process_group(0)`, `SIGTERM(-pgid)` → 2 с grace → `SIGKILL(-pgid)` строго **до** `waitpid()` (при `pgid > 1`, исключая reuse PGID) + закрытие pipe по grace-дедлайну; на Windows — Job Object (`AssignProcessToJobObject`/`TerminateJobObject`). Связывается с `shutdown`/graceful уже в фазе 3 (укладывается в `before-quit` 5000 мс), а с `CancelToken` (`stop(interrupt)`) — в `6 late`.
  - *Streaming, redaction и бюджет:* хост агрегирует прогресс через `heartbeat` (`activity`, ≤ 1 раз / 2 с, без сырого stdout). Единый `redact()` (включая PEM/JWT/Basic/Cookie/URI-userinfo/`HARNESS_OWNER_PASSWORD`) прогоняется по полному логу до атомарной записи в `<session>/artifacts/<artifact_id>.log` (`O_EXCL`+`0600`) и до нарезки. В контекст модели идёт `tail` (≤ 2 KiB + краткий head) в escaped `<untrusted_content>`; в `evidence[]` для UI — только `{check_id, status, exit_code, error_code, artifact_id}` без сырого `tail` (B4, лимит кадра ≤ 48–64 KiB).
  - *Классификация исходов:* `real_fail` (ошибка проверки → `repeated-failure-guard` по нормализованной сигнатуре `(check_id, error_code, msg_hash)` с очисткой дат/PID/путей/UUID, стоп после 2 одинаковых без правок), `timeout` (очистка дерева процессов), `infra` (`ENOENT`/`EACCES`/нет раннера → немедленный стоп без авто-фиксов), `flaky` (опциональный 1 rerun без правок дал `pass` → пометка `flaky` в `evidence[]`).
  - *Планируемые тесты (`NOT RUN`):* `test_verification_loop.py` (`test_verify_run_denied_in_read_only_and_arg_injection`, `test_runner_tail_truncation_and_redaction`, `test_failure_classification_infra_flaky_timeout_real`, `test_killpg_cleans_process_tree`), `test_repeated_failure.py`.
- Если tool уже дал side effect, но результат неизвестен — `effect="unknown"`, шаг `aborted`, не `passed`.

### 6.4. Тесты

`harness/tests/test_stop_interrupt.py` `(alias test_interrupt.py)`:

- graceful во время slow `read`/`write`: tool дорабатывает, `aborted=false`, checkpoint, exit 1;
- interrupt до tool: `step.aborted`, `effect=none`, модель больше не вызывается;
- interrupt во время `read` (порционная проверка): observation не фабрикуется, `aborted=true`;
- interrupt во время `write`: нет полуфайла, `effect=none|applied`, никогда не `passed`;
- non-interruptible tool → `stop.deferred`, затем `stopped`, честный флаг;
- повторный SIGINT/SIGTERM; SIGKILL → resume с checkpoint и предупреждением;
- `stopped`/`aborted` не считаются success, `completed` только finish без partial.

Обновить `test_cooperative_cancel.py`, `test_events_steer_recovery.py`, `test_handoff.py`, `test_cli_full.py`.

### 6.5. Acceptance

- Graceful stop всегда завершает текущий tool и пишет checkpoint.
- Interrupt не убивает поток и не рвёт запись; если не может — честно `stop.deferred`/`effect=unknown`.
- В журнале нет `step_done` для прерванного шага; есть `step.aborted`.
- Терминальный статус/исход не выдаёт остановку за успех; resume работает.
- SIGINT/SIGTERM в CLI и sidecar ведут себя одинаково по контракту.

### 6.6. Риски

- Синхронные C-вызовы/HTTP нельзя прервать из Python; план не обещает жёсткое убийство.
- `KeyboardInterrupt` в любом месте `_run_session` может испортить состояние — тесты на границы и fail-closed.
- Interrupt во время `write` без atomic-write опасен — gate.
- Сигналы в Windows/потоках ограничены; sidecar-тесты должны учитывать платформу.

---

## 7. E. Checkpoint per write / явный write-hook

### 7.1. Решение

Ввести **явный write-hook** в `AgentLoop._execute` и включить per-write checkpoint для root; для детей — durable write journal, root checkpoint на следующей безопасной границе. Это не второй checkpoint-файл и не `TurnCheckpointStore`.

### 7.2. Изменения

| Файл/функция | Изменение |
|---|---|
| `harness/write_hook.py` (новый) | `WriteHook`: `before(agent,step,action,stage)` → intent с `base_sha256` и `expected_result_sha256` (вместо одного `action_hash`), `fsync`; `after(..., status, result_sha256, effect)`; `WriteJournal` reader для resume; lock |
| `loop.py:_execute` | для `action.type=="write"` и `patch.apply_*` (`1..5 core`: фазы 2/3 — включение в `actions.ACTIONS` + `safety.py` + исключение из `READ_ONLY_TOOLS` + stale-read guard из `§2.5.1`; `6 late` — подключение к `WriteHook`): после approval/PreToolUse и до `call()` — `before`, root `_checkpoint(reason="write_before")` (**при сбое `before` или `write_before` checkpoint запись отменяется, fail-closed!**); `base_sha256` передаётся в `atomic_write_bytes(..., expected_base_sha256=base_sha256)`; после `_done_step`/ошибки — `after`, root `_checkpoint(reason="write_after")`; ошибка post-write checkpoint помечает `partial/limitations` |
| `loop.py:_checkpoint` | параметры `reason`, `write_seq`, `stage`; state v3 (`write_seq` хранится в `checkpoint.json` и `writes.jsonl`, **не** в wire-событии `checkpoint`); событие `checkpoint {step, path, reason, durable}` (где `path` — безопасный относительный/логический путь без абсолютного пути хоста и без `write_seq` по `PROTOCOL.md §5`) |
| `session.py` | `Session.write_checkpoint` остаётся атомарным; добавить observer-callback для `checkpoint` (sidecar), не менять формат без версии |
| `config.py:SessionConfig` | `checkpoint_on_write: bool = True` (для v0.0.2), `checkpoint_every` остаётся fallback; валидация |
| `loop.py` после `wait_children` (local) | вызывать root `_checkpoint()` в **`finally`** после завершения/сбоя/остановки локальных детей, чтобы их journal/итоги попадали в состояние даже при `ToolError` |
| `tools.py` / `patch.py` / `atomic_write.py` | **Единый пайплайн редактирования (`1..5 core`: фаза 1 `atomic_write`, фазы 2/3 `edit-actions`):** запрет `.resolve()` до `lstat`, полная проверка `secret_paths` (не только basename), `dir_fd`+`O_NOFOLLOW`+`st_nlink==1`+`O_EXCL`+`fsync(dir)` и `expected_base_sha256`: (1) exact `SEARCH/REPLACE` (строго 1 совпадение; 0/≥2 → `NotFoundError`/`AmbiguousMatchError`); (2) multi-file `unified_diff` (валидация длин hunk, контекстных строк и неперекрытия, сборка всех файлов до атомарной записи, сохранение CRLF/UTF-8, отказ на бинарных); (3) контролируемый `fuzzy anchor recovery` (только при 0 точных совпадений: trailing whitespace и уникальный сдвиг ±N строк при 100% уникальном совпадении обоих edge-контекстов и валидном `base_sha256`, **запрет indentation-normalization для `.py`/`.yaml`/`.yml`/`Makefile`**; добавляет `fuzzy_matched: true` и нормализованный diff в observation; ≥2 кандидатов или смена `base_sha256` → 0 байт на диск). Write hook вызывается loop, а не LocalPort, чтобы работать с любым портом |

### 7.3. Поток одного write и конфликтно-безопасный откат

1. Approval/JEV/PreToolUse (с повторной валидацией при `updated_input`, §2.5) + stale-read guard (`ReadTracker`, §2.5.1).
2. `WriteHook.before` (`6 late`): вычислить `base_sha256` (через `dir_fd`/`O_NOFOLLOW`/`st_nlink==1`) и `expected_result_sha256`; записать intent `{path, phase:"intent", step, agent, base_sha256, expected_result_sha256, stage_id}` + `fsync`.
3. Root `_checkpoint(reason="write_before")` (`6 late`); child — только intent. **Если шаг 2 или 3 упал, шаг 4 отменяется (никакой записи без pre-write checkpoint).**
4. Atomic write (`1..5 core`, фаза 1): `atomic_write_bytes(..., expected_base_sha256=base_sha256)` — проверка `secret_paths`, стратегия `SEARCH/REPLACE` / `unified_diff` / controlled `fuzzy anchor recovery` (для `patch`), temp+`O_EXCL`+`fsync`+`replace`+`fsync(dir)`; внешняя правка, изменившая файл между шагом 2 и 4, даёт `ConflictError` и не затирается; результат/`result_sha256` + немедленная инвалидация/обновление `ReadTracker`.
5. `_done_step` (observation, с `fuzzy_matched: true` при нечётком якоре) или ошибка.
6. `WriteHook.after` (`6 late`): `committed|failed|aborted` + `result_sha256`/`effect`.
7. Root `_checkpoint(reason="write_after")` (`6 late`); событие `checkpoint` (канонические поля `step, path(rel), reason, durable` без `write_seq`).
8. При crash между 2 и 7 (включая `kill -9` между шагом 6 `committed` и шагом 7 `write_after`!) resume читает `writes.jsonl`, находит как unresolved intent, так и расхождение `checkpoint.write_seq < writes_last_seq`, достраивает/отмечает потерянное observation и добавляет предупреждение «возможна частичная запись или незавершённый post-write checkpoint, сверь diff»; не притворяется, что write не было.
9. **Откат (clean-room ZCode 4.0 `Safe / Unsafe / Ignored`):** откат заблокирован при активном цикле/ожидании; предпросмотр проверяет непрерывность цепочки `writes.jsonl` (`base_sha256 == prev_result` — иначе `Unsafe` при внешней правке пользователя между правками агента), сохраняет `st_mode`, проверяет `lstat` до `unlink`/`os.replace` (не трогает симлинки и смену типа файл ↔ каталог), и ведёт идемпотентный rollback-журнал.

### 7.4. Тесты

`harness/tests/test_atomic_write.py` (`1..5 core`, `NOT RUN`):

- `test_patch_atomic_write`, `test_search_replace_ambiguous_rejected`, `test_fuzzy_anchor_unique_context_and_hash_guard`;
- `test_fuzzy_rejects_python_indent_shift_and_crlf_preserved`;
- `test_stale_read_guard_blocks_externally_modified_file`, `test_patch_large_file_via_slice_and_parallel_read_race`.

`harness/tests/test_tool_passport_and_scheduler.py` (`1..5 core`, `NOT RUN`, внести в `PLAN.md §Test manifest`): `test_parallel_readonly_and_serial_destructive` (плюс `test_subagent_behavior.py::test_result_budget_host_isolation`, `::test_read_tracker_invalidated_on_write_and_compact`).

`harness/tests/test_checkpoint_on_write.py` (`6 late`, `NOT RUN`):

- before/after вызываются ровно один раз, checkpoint до и после, observation внутри after-checkpoint;
- checkpoint содержит `write_seq`, `last_checkpoint_reason`, `stage`, `write.path/hash`;
- сбой `write` → after `failed`, checkpoint, наблюдение ошибки, нет ложного success;
- crash-симуляция: intent без after → resume warning + diff-проверка;
- child write: journal есть, root checkpoint не перезаписан чужим состоянием; после wait_children — checkpoint;
- `checkpoint_on_write=false` — только cadence 10;
- нет второго `checkpoint.json`; `TurnCheckpointStore` не тронут.

Обновить `test_resume.py` (write-heavy сценарий), `test_artifacts.py`/`test_session` при необходимости.

### 7.5. Acceptance

- После каждого root `write` есть checkpoint «до» и «после» с reason и write_seq.
- Write journal durable и переживает kill -9; resume честно предупреждает о возможной частичной записи.
- Write не становится атомарным «сам собой»: без `atomic-write` E не закрывается.
- Checkpoint не ломает cadence/finish/steer/server-children; старые v1/v2 читаются.

### 7.6. Риски

- Checkpoint на каждый write копирует всю историю сообщений: latency/размер. Нужен замер; при превышении — лимит/флаг, но тогда acceptance честно говорит «coalesced», а не per-write.
- Write-hook в loop может быть обойдён `port_factory`/прямым `LocalPort.write`; `patch.apply_*` (`apply_search_replace`, `apply_unified_diff`, manifest) и `TurnCheckpointStore` также обязаны проходить через `atomic-write` + secret-gate (фаза 1, B2/N1/N7) и общий write-journal при подключении к loop, а не оставаться вне gate.
- Сбой fsync/checkpoint после успешной записи — риск «эффект есть, точки нет»; fail-closed в отчёт, не тихий success.

---

## 8. F. Cycle token и at-least-once ledger

### 8.1. Модель

`harness/cycle.py` (новый):

- `CycleToken`: `cycle_id`, `session_id`, `project_root`, `folder_token`, `pid`, `start_time` (кроссплатформенный идентификатор старта процесса: `/proc/<pid>/stat` starttime на Linux, `ps`/`sysctl` или Win32 `GetProcessTimes`), `started_at`, `heartbeat_at`, `status` (`running|stopping|stopped|completed|error|abandoned`), `owner_nonce`.
- `CycleRegistry(project_root, *, state_dir)`: **единая блокировка `active.lock` per-`folder_token`** в `<session.dir>/cycles/<folder_token>/active.lock` (`fcntl`/`msvcrt`, как в `handoff._lock`; **запрещено вызывать `unlink(active.lock)` в `release()`/`recover_stale()`**, чтобы исключить гонку inode при `flock`!). Это гарантирует отсутствие split-brain как между разными проектами в `read_only`, так и между `read_only` и `ask`/`full` на одной папке. Каталог артефактов цикла — `<workspace>/.harness/cycles/<cycle_id>/` (в режиме `read_only` — `<session.dir>/cycles/<folder_token>/<cycle_id>/`, без записи в `workspace`); `token.json` пишется **атомарно под удержанным `flock`** (при сбое между `flock` и записью `token.json` следующий старт с свободным `flock` безопасно отрабатывает `recover_stale()`). Порядок локов: **`CycleRegistry` → `HandoffStore`** (в `run_task`/`resume_task` `CycleRegistry.claim()` вызывается строго **до** `HandoffStore.claim()`, исключая инверсию локов с sidecar); `claim()` неблокирующий, `heartbeat()`, `release(token)`, `recover_stale()`. Межпапочный индекс активных циклов `<session.dir>/active-cycles.json` (без второго `<appData>/cycles.json`) имеет **единственного писателя — host-супервизор** (атомарная запись под единым host-локом, исключая гонку `flock` между Python и Node/Rust); sidecar пишет только per-folder `active.lock`/`token.json`.
- Один активный цикл на проект: второй `claim()` → `CycleBusy`/exit 3, без запуска второго sidecar.
- **Разделение lease-владения и heartbeat (паттерн Hermes + Antigravity + Hoplite clean-room):** stale проверяется по `flock` + `(pid, start_time, owner_nonce)` — мёртв ли процесс и совпадает ли владелец; **пауза `heartbeat > 30 с` сама по себе НЕ делает токен stale** (иначе `ModelConfig.timeout = 120.0` в `config.py:32` или синхронный `wait_children` вызовут ложный перехват живого цикла!). `heartbeat_at` используется только как индикатор прогресса UI. При восстановлении мёртвого токена `recover_stale()` переводит его в `abandoned`, пишет `cycle.recovered`, новый старт предупреждает. Живой токен не отбирается.
- `EventLedger(cycle_dir)`: append-only `events.jsonl`, `seq` и `event_id`, fsync до stdout; при чтении/replay проверяется завершающий `\n` и валидность JSON последней строки — оборванный при `kill -9` хвост отбрасывается с warning (как в `handoff.py:317-321`), без падения replay; `emit()` возвращает `seq`; `read_from(seq)`; дедуп по `event_id`; тот же `seq` с другим payload → `sidecar_protocol`.
- `HandoffStore` остаётся владельцем терминальной квитанции; ledger-событие `finished` ссылается на `receipt_id`/`attempt_id`, не дублирует статус.

### 8.2. Stop/close semantics

- `stop` идемпотентен: повтор с тем же cycle id/mode возвращает тот же `command.ack`; второй экземпляр не стартует.
- `close`/stdin EOF: graceful stop → checkpoint → `finished`/`stopped` в ledger → release token → exit.
- SIGKILL: token остаётся; следующий старт видит stale/recover, checkpoint последний; terminal event не выдумывается, handoff восстановит `died/unknown`.
- **At-least-once:** событие пишется в ledger **до** отправки в stdout; при reconnect `cycle.follow` с `from_seq` повторяет, клиент дедуплицирует по `event_id`.

### 8.3. Тесты

`harness/tests/test_cycle_registry.py`, `test_event_ledger.py`:

- два `start` одного проекта → второй conflict, один sidecar;
- stale token после kill -9 → recover с предупреждением; живой не отбирается;
- `stop` дважды идемпотентен; release только владельцем;
- ledger: порядок seq, replay без потерь, дубль event_id не дублируется, расходящийся payload на том же seq → `sidecar_protocol`, resync через `status.last_seq`;
- terminal event записан до stdout; crash до/после — handoff и ledger согласованы;
- `Budget.cycles` не используется как cycle token (регресс-тест).

### 8.4. Acceptance

- Нельзя запустить два цикла на один проект.
- После kill -9 есть либо честное восстановление, либо честное предупреждение; terminal-исход не выдуман.
- Stop/close идемпотентны, события не теряются и не дублируются у потребителя.
- Cycle token/ledger не создают второй checkpoint и не подменяют handoff.

### 8.5. Риски

- PID reuse может принять живой процесс за stale; хранить start-time/nonce и heartbeat.
- Файловые lock на NFS/Windows ненадёжны; для v0.0.2 — локальная ФС, тест на поведение при Busy.
- Ledger растёт без TTL; добавить retention/cleanup, не удаляя до ACK.
- `.harness/` должен быть в `.gitignore`; иначе ledger попадёт в проект.

---

## 9. G. Sidecar и bridge/sidecar events

### 9.1. Sidecar

`harness/src/harness/sidecar.py` (новый):

- `Sidecar`: долгоживущий процесс, duplex JSONL stdin/stdout, один объект на строку (единый лимит кадра ≤ 64 KiB); диагностика в stderr; `ready` при старте как startup-handshake **вне `EventEnvelope` и вне `seq >= 1`** (без `seq` и `cycle`, чтобы до `start` и на `resume` при `last_seq > 0` не вызывать ложный `sidecar_protocol`; `capabilities`: `ask_user|stage|steer|interrupt|permission|follow`, без `"stop_all"`).
- Команды: `start` (полный payload по `../PROTOCOL.md §4.1`: `cycle`, `session`, `resume`, `workspace`, `folder_token`, `goal`, `role`, `permission`, `deadline`, `stages?`, `network`, `limits?`), `steer`, `stop`, `status`, `answer`, `permission`, `shutdown`. Каждый `id` → RPC-ответ `{v:1, id, ok, cmd, result|error}` (без поля `event`/`seq`); неизвестная команда — RPC-ошибка / `error`, не падение.
- Поток исполнения: worker thread с `run_task`/`resume_task`; `Deps` получает `observer` → emitter, `steer=LocalSteerTransport`, `cancel=CancelToken`, `questions=QuestionStore`; `CycleRegistry`/`EventLedger` — до старта (`engine_approval` выводится строго из `permission`: `read_only|ask`→`careful`, `full`→`ultra`).
- `status`: `cycle`, `session`, `state`, `step`, `last_seq`, `stage`, `children`, `pending_questions` (полные DTO), `pending_permission` (полный DTO/`null`), `last_checkpoint`, `waiting_on` (`none|model|tool|children|question|permission`), `aborted`, `partial`, `summary?`, `limitations?`.
- Закрытие stdin/SIGTERM — graceful stop + checkpoint + `stopped`/`finished` + exit (`1` для `stopped`); SIGKILL — последний checkpoint/ledger; второй сигнал — interrupt (при `stop.deferred` host отменяет короткий `interrupt_grace_ms` 2000 мс и переходит на graceful-budget).
- Не использовать серверный `task.run`/SSH/`--detach`; только локальный harness.

**Единый транспорт для desktop v0.0.2 (паттерн Antigravity + Hermes):** один долгоживущий `harness sidecar --json --config ...` под управлением host-супервизора (`LocalFolderBridge` / `bridge.rs`) по duplex stdio JSONL — **без** `commands.jsonl` spool в рабочей папке и **без** one-shot `harness cycle start`. Для `cycle.follow` host держит ограниченный per-subscriber буфер (backpressure), при переполнении схлопывая только `heartbeat`.

### 9.2. События (полный канонический набор, `../PROTOCOL.md §5`)

`ready`, `cycle.started`, `cycle.resumed`, `cycle.recovered`, `stage.started`, `stage.finished`, `step`, `step.aborted`, `child.started`, `child.finished`, `permission.request`, `permission.resolved`, `question`, `question.answered`, `steer.accepted`, `steer.applied`, `checkpoint`, `stopping`, `stop.deferred`, `stopped`, `finished`, `provider.retry`, `provider.fallback`, `usage`, `budget.warning`, `error`, `heartbeat`.

Поля — по §2.1 и `../PROTOCOL.md §5`; `stopped` содержит `reason`, `partial`, `aborted`, `effect`, `last_checkpoint`, `models_used?`; `finished` — `summary`, `partial`, `stop_reason`, `exit_code`, `stage?`, `limitations?`, `models_used?` (в `step` `models_used[]` не передаётся). `model_error` и fatal `provider_circuit_open` отображаются строго в `CycleState="error"`. RPC-ответы на команды (`ok:true`/`ok:false`) не являются событиями.

### 9.3. CLI и bridge

CLI (`cli.py`):

- `harness sidecar --json --config ...` — единый stdio-режим (используется и host-супервизором, и тестами; фиксированные argv, без shell и `--detach`).

`harness-app/src/shared/bridge-contract.json` + host sidecar-супервизор:

- операции: `cycle.grant`, `cycle.start` (grant `cycle`; запускает `harness sidecar --json --config {config}` и передаёт полный `start`-конверт в stdin), `cycle.steer`, `cycle.stop`, `cycle.status` (включая `cycle.status({})` для списка активных циклов вместо запрещённого `cycle.listActive`), `cycle.follow` (stream с `from_seq` только при reload/`follow_gap` с проверкой `folderId`; в штатной работе единый `onEvent` маршрутизируется по `event.cycle` с привязкой `permission_id` к `(folderId, cycle)`), `cycle.answer`, `cycle.permission`, `cycle.stopAll` (обход `<session.dir>/active-cycles.json`, в `1..5 core` только при `before-quit`, в `6 late` — кросс-папочный UI `stop_all`), `diagnostics.bundle` (`[0.5 fake | 1..5 core (1, 3, 5)]`, host-only RPC, `folder:"required"` для цикла или `app`-scope с `confirmation:"native"`, native `showSaveDialog` + `O_NOFOLLOW` + `atomic_write` `0600` без записи в `workspace`, без возврата `stderr`/host-пути в renderer, без обязательности `events.jsonl`/v3 в ф.1), `cycle.export` (`[0.5 fake | 4 real]` после `D4`, host-RPC с `folder:"required"`, `cycle` UUID, native `showSaveDialog`/redacted clipboard без записи в `workspace`, Tauri `B7` parity, `redact()` + `secret_paths` + Markdown/HTML escaping), `mcp.testConnection` (`confirmation:"native"` + `network_gate` `N5`, `forbidden` при `network:"denied"`), `cycle.diff`, `cycle.rollbackPreview`, `cycle.rollback` (все три `folder:"required"`, `paths` ≤ 500 и ключи `resolutions` валидируются `safeRelPath` + `secret_paths`/VCS-deny, plain object + enum `"keep_current"|"revert_agent"`; `cycle.rollback` имеет `mutation:true`, `confirmation:"native"`/grant и запрещён при активном/waiting цикле);
- параметры: `goal` (`text:20000`), `text` (`text:4000`), `cycle` (`name`/uuid), `mode` (`["graceful","interrupt"]`), `from_seq` (`integer:0:...`), `permission` (`["read_only","ask","full"]`), `question_id`, `option_id`/`text`, `permission_id`, `decision` (`["allow_once","allow_session","allow_project","deny"]`); единые правила валидации в `contract-rules.json` (i64 и UTF-8 байты без дрейфа `contract.ts` vs `contract.rs`);
- grant `cycle`: scope `folder` (`folderId` + `draftId`), TTL 15 мин, one-shot на `cycle.start` (списывается **атомарно до `await`**); `cycle.stop` — по `cycle` id, принадлежащему `folder`, без grant; `steer/status/follow/answer/permission` — проверка принадлежности `cycle` id / `folder`;
- изоляция: renderer передаёт только DTO/`folderId`; argv/env/пути не проходят; `runner.ts`/`runner.rs` передают sidecar явный allowlist `env` (`env_clear()` вместо `{ ...process.env }`); `folders/<id>.toml` пишется атомарно; preload не расширять; неизвестная операция/параметр — `contract.ts`/`contract.rs` error.

`LocalFolderBridge` / `bridge.rs`: добавить sidecar-супервизор (`cycle.*`), не строить команды из renderer; закрытие окна (`before-quit` / Tauri close) шлёт `shutdown`/SIGTERM активным sidecar и ждёт checkpoint.

### 9.4. Тесты

Python / TS / Rust:

- `harness/tests/test_sidecar_protocol.py` `(alias test_sidecar.py)`: фаза 3 — `ready`, `start/status/steer/stop(graceful)/permission/shutdown`, unknown command, RPC-ответы без `event/seq`, stdout только JSONL (≤ 64 KiB), stdin EOF/SIGTERM graceful, SIGKILL → checkpoint; фаза 6 — события `stage.*`, `question`, `stop(interrupt)`/`stop.deferred`.
- `harness/tests/test_cli_cycle.py`: argv-парсинг `harness sidecar --json --config ...`, exit codes, отсутствие `--detach`/SSH.
- `harness/tests/test_repeated_failure.py`: ограничение повторов одинаковой ошибки в sidecar.
- `harness/tests/test_desktop_bridge_protocol.py` + `harness-app/tests/bridge.test.ts` (`::diagnostic_bundle_redacted_no_cli_path`) + `electron-tauri-parity.test.ts` + `src-tauri` integration: `cycle.*`/`diagnostics.bundle`/`cycle.export` присутствуют, атомарное списание grant до `await`, `grant` без `folder` запрещён, `env` allowlist, follow reconnect, renderer-no-process, неизвестная операция отклонена.
- Провайдер, бандл, экспорт, мультипроект и офлайн (`NOT RUN`): `harness/tests/test_provider_resilience.py`, `harness/tests/test_protocol_contract.py`, `harness-app/tests/ui/provider-failover.test.tsx`, `harness/tests/test_diagnostic_bundle.py`, `harness/tests/test_redaction.py`, `harness/tests/test_cycle_export.py`, `e2e/cycle-result-export.spec.ts`, `harness-app/tests/ui/multiproject-rail.test.tsx`, `harness/tests/test_offline_degradation.py`, `harness/tests/test_network_gate.py`, `harness-app/tests/ui/offline-degradation.test.tsx` (`test_global_stop.py` и `e2e/global-stop.spec.ts` — `6 late`).

### 9.5. Acceptance

- Долгоживущий sidecar запускает/возобновляет цикл, отдаёт события, принимает `steer/stop/status/answer/permission/shutdown`; неизвестная команда не валит процесс.
- `cycle.*` есть в контракте, парсится host-супервизором и `harness sidecar`, grant enforced атомарно, renderer не запускает процесс и не видит `env`/`cli`/`stderr`.
- Закрытие stdin/SIGTERM → graceful checkpoint; SIGKILL → честное восстановление/предупреждение.
- События `stage.*`/`question`/`stop.deferred`/per-write `checkpoint` появляются только после работ A/B/D/E (фаза 6); в фазе 3 sidecar не выдумывает их.
- Один cycle token на проект (`flock` + `owner_nonce`); follow после reconnect + `status` resync (`last_seq`, полные DTO) не теряет и не дублирует события.

### 9.6. Риски

- Рассинхрон между фазой 3 (`F+C`) и поздней фазой 6 (`A/B/D/E`) — capabilities в `ready` и feature flags не дают показывать неподдержанные события.
- stdout contamination ломает JSONL — все логи в stderr, строгий парсер, лимит кадра ≤ 64 KiB.
- Grant double-spend / обход через прямой `cycle.stop` — атомарное списание grant до `await` и проверка принадлежности `cycle` id/`folder`.
- Sidecar-потоки и сигналы: остановка только в main thread; `waiting_user` не блокируется `wait_children`.
- UI начнёт показывать stage/question до готовности engine — feature flag и контрактные события.

---

## 10. Порядок и гейты

| Шаг | Фаза | Работа | Gate (без него дальше нельзя) |
|---|---|---|---|
| 0 | 0 | Контракты §2, `PROTOCOL.md`, checkpoint v3 schema, feature flags, docs reconciliation | schema/тесты version 1/2/3; никаких second checkpoint |
| 1 | 2 | F token/ledger (`flock`+`owner_nonce`) | два старта conflict; replay/идемпотентность; kill -9; `read_only` вне `workspace` |
| 2 | 2/3 | C steer | safe boundary при slow write; duplicate/ACK crash |
| 3 | 3 | G sidecar/bridge (базовый срез на F+C) | долгоживущий JSONL sidecar, `cycle.*`, atomic grant, follow replay, renderer-no-process |
| 4 | 6 (late) | E write-hook | `atomic-write` + `patch.apply_*` + checkpoint before/after + write journal |
| 5 | 6 (late) | D stop/interrupt | graceful/interrupt/aborted/`stop.deferred`; нет `step_done` для aborted |
| 6 | 6 (late) | B stage | start/finish + resume N; v1/v2/v3 совместимы |
| 7 | 6 (late) | A ask_user + расширение G (`A/B/D/E`) | waiting_user (без блокировки `wait_children`)/queue/answer/idempotency; `jev_ask` отдельно |
| 8 | 7 | Acceptance | все матрицы §11; docs обновлены; старые тесты зелёные |

---

## 11. Сводная матрица acceptance

| ID | Проверяемое обещание | Тесты (канон — `../PLAN.md §Test manifest`) | Gate |
|---|---|---|---|
| A | Вопрос владельцу, не JEV; очередь; `waiting_user`; ответ идемпотентен; close/resume | `test_ask_user_contract.py`, `test_ask_user_queue.py`; alias `test_ask_user.py`; `test_jev.py` | schema + waiting + resume + critic deny |
| B | Stage start/finish; step/event группировка; resume N; старые checkpoint | `test_stage_events.py` (alias `test_stage.py`), `test_resume.py`, `test_server_children_recovery.py` (update v3) | v1/v2/v3 round-trip |
| C | Steer только на safe boundary; очередь durable; ACK после checkpoint | `test_steer_queue.py`, `test_sidecar_steer.py`, `test_events_steer_recovery.py` | slow write не прерван |
| D | Graceful завершает tool; interrupt честно `aborted`; SIGTERM/SIGINT | `test_stop_interrupt.py` (alias `test_interrupt.py`), `test_cooperative_cancel.py`, `test_handoff.py` | нет `step_done` для aborted; exit 1 |
| E | Checkpoint до/после write; write journal; resume warning | `test_checkpoint_on_write.py`, `test_resume.py` | atomic-write prerequisite |
| F | Один цикл на проект; ledger at-least-once; stop/close идемпотентны | `test_cycle_registry.py`, `test_event_ledger.py` | kill -9 + replay |
| G | Sidecar JSONL; `cycle.*`; grant; события; renderer-no-process | `test_sidecar_protocol.py` (alias `test_sidecar.py`), `test_cli_cycle.py`, `test_repeated_failure.py`, `test_desktop_bridge_protocol.py`, `harness-app` E2E | все команды + follow reconnect |
| — | Нет ложного успеха: stopped/aborted/partial не `completed` | `test_loop.py`, `test_handoff.py`, sidecar tests | отчёт/exit/квитанция совпадают |

**Общий Definition of Done:** каждый пункт имеет код, тесты, обновлённые docs без формулировок «это уже есть»; `pytest` целевых файлов и полный `harness/tests` зелёные; desktop contract/TS проверки зелёные; старые сценарии (JEV, server steer, handoff, SQLiteSession, server children) не сломаны. Без этого статус — план, не v0.0.2.

---

## 12. Риски (сводно)

| Риск | Вероятность/эффект | Митигация |
|---|---|---|
| Scope: 7 функций перенесены из отложенных в v0.0.2 (поздняя фаза), docs должны быть синхронны | высокий/высокий | этот план + `SCOPE.md`/`DECISIONS.md`; отдельный `go` владельца; feature flags |
| Checkpoint per write раздувает файл/latency | высокий/средний | замер, лимит, компактный state; честно называть coalesced, если не per-write |
| Interrupt синхронного tool невозможен | высокий/высокий | cooperative CancelToken, `stop.deferred`, `effect=unknown`; никогда не выдавать за passed |
| Write без atomic-write рвётся | высокий/высокий | gate `atomic-write`; E/D не закрывать до него |
| Child writes вне root checkpoint | средний/высокий | write journal + resume warning + checkpoint после wait_children |
| `ask_user` блокирует единственный поток | средний/средний | safe boundary, broker/close wake, запрет headless без канала |
| Stage/steer ломают старые checkpoint | средний/средний | версии 1/2/3, миграционные тесты, поля опциональны |
| Cycle token stale/PID reuse | средний/высокий | `flock` + `(pid, start_time, owner_nonce)`, recover с переводом старого в `abandoned` (без ложного отбора по `heartbeat > 30с`) |
| Ledger теряет/дублирует события | средний/высокий | fsync до emit, `event_id` дедуп, `status.last_seq` resync, replay тест |
| Bridge обходит grant/запускает процесс из renderer | низкий/критический | allowlist argv, grant cycle, contract/preload/E2E |
| Секреты в вопросах/событиях | средний/высокий | redact до записи, тесты, никаких тел файлов |
| Старые тесты ожидают version 2/отказ v3 | высокий/низкий | обновить `test_server_children_recovery.py` явно |

---

## 13. Rollback и feature flags

- Каждая работа за флагом в новом `[engine]`/`[cycle]` разделе config (с валидацией): `ask_user`, `stage`, `steer`, `interrupt`, `checkpoint_on_write`, `cycle_ledger`, `sidecar`.
- Пока gate не пройден, флаг `false`; после acceptance для v0.0.2 — `true` для sidecar, `ask_user` — только при наличии question-broker.
- Rollback: флаг `false` возвращает старое поведение; файлы `questions.jsonl`/`steer.jsonl`/`writes.jsonl`/`.harness/cycles` остаются читаемыми, но не используются; checkpoint v3 читается, v2-клиенты не ломаются.
- Никаких коммитов/публикаций/установок без отдельного разрешения владельца.

---

## 14. Обязательное обновление docs при реализации

- `README.md`: §Scope, «Что не входит» — A–G в v0.0.2 (поздняя фаза), `Current engine gaps`; **уже синхронизировано с `SCOPE.md`**, при реализации обновить статусы.
- `PLAN.md`: work items A–G в фазах 2/3/6 (поздняя фаза); traceability `NOT RUN`; единый test manifest; **уже синхронизировано**, при реализации обновить статусы.
- `FUNCTIONAL.md`: §1 термины, §3.1 ask_user, §4 stop/interrupt, §8 stage, §10 checkpoint, §15 инварианты; **уже обновлено** на позднюю фазу.
- `ARCHITECTURE.md`: §3 протокол (канон `PROTOCOL.md`), §4 состояния, §7 steer/stop, §8 checkpoint, §12 bridge.
- `DECISIONS.md`: таблица §3 — статусы A–G; §8 текущее состояние; **обновлено**.
- `DESIGN.md`: состояния «ждёт ответа», «этап N/M», «прерванный шаг» — v0.0.2, поздняя фаза, с честными ограничениями.
- `SUBAGENTS.md`: `can_ask_user`, `max_turns`→`Limits.steps`, registry all call sites; обновлено.
- `core/ENGINE-PLAN.md`: этот файл — источник правды по engine-работам; после реализации обновить статусы, не удаляя риски.
- **Синхронизация `PROTOCOL.md`, `PLAN.md` и `client/CLIENT-ARCH.md` (следующая волна):**
  - добавить код ошибки `steer_queue_full` в `PROTOCOL.md §10`;
  - уточнить в `PROTOCOL.md §2, §5` startup-handshake `ready` вне `seq >= 1` цикла (или `epoch`) для `resume`, стриминг прогресса `VerificationRunner` через `heartbeat` (`activity`) и поля `evidence[]` (`{check_id, status, exit_code, error_code, artifact_id}` без сырого `tail` по B4)/`not_checked[]`/`fuzzy_matched` в `finished`/`step` (`≤ 48–64 KiB`);
  - добавить `test_tool_passport_and_scheduler.py`, `test_atomic_write.py`, `test_verification_loop.py` в `PLAN.md §Test manifest` со статусом `NOT RUN`;
  - устранить дрейф в `client/CLIENT-ARCH.md` по канону `PROTOCOL.md` и `ENGINE-PLAN.md`: убрать `option_id: number`, `question.answered.by: "timeout"`, `"stop_all"` из sidecar `ready.capabilities`, `exit 0` для `stopped` (зафиксировать exit `1`), второй реестр `<appData>/cycles.json` (единый `<session.dir>/active-cycles.json`), отменять `2000 мс` `interrupt_grace_ms` при `stop.deferred`, согласовать единый `5000 мс` shutdown budget (`detached:true`/kill `-pgid`) и убрать расхождение по `ready` `seq:1` при `resume`.

---

## 15. Решения владельца (закрыты в `DECISIONS.md §6`, 2026-12-01)

1. **Имена stage-действий (`D16`):** зафиксированы `stage_start`/`stage_finish`.
2. **Политика interrupt (`D15`):** `stop.deferred` / safe point имеет приоритет над `effect:unknown` (`6 late`).
3. **Транспорт desktop (`D6`):** единый долгоживущий `harness sidecar --json --config ...` (duplex stdio JSONL) под управлением host-супервизора — без `commands.jsonl` spool и `--detach`.
4. **Дефолты флагов (`D24`) и `D30`:** после acceptance флаги остаются `opt-in` до стабильного soak (`D24`); при `usage = Not tracked` в режиме `until_stop` обязателен fallback-лимит `100` шагов / `60` минут (`D30`). (Также `PROTOCOL.md` и `PLAN.md §Test manifest` синхронизированы по §14.)
