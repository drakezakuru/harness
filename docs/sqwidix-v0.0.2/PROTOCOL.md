# Sqwidix v0.0.2 — PROTOCOL (единая схема UI ↔ sidecar)

> **Исторический снимок v0.0.2.** «Не реализовано» ниже описывает состояние на 2026-11-30. Для текущего формата сверяйте [Python-схему цикла](../../harness/src/harness/cycle_protocol.py) и [контракт моста](../../harness-app/src/shared/bridge-contract.json); наличие операции в общем контракте не доказывает её работу в обоих хостах.

**Статус:** канонический целевой протокол. **Не реализовано.** Ни sidecar, ни `cycle.*` в bridge, ни эти события в коде на 2026-11-30 нет. Документ не утверждает, что контракт работает; он фиксирует одну схему, чтобы `client/CLIENT-UX.md`, `client/CLIENT-ARCH.md`, `ARCHITECTURE.md` и `core/ENGINE-PLAN.md` не расходились.

**Область:** локальный sidecar (Python) ↔ host (Electron/Tauri) ↔ renderer. Не серверный `task.run`, не SSH, не удалённый рой.
**Связанные:** `SCOPE.md` (фазы), `SECURITY-BLOCKERS.md` (grant/permissions), `PLAN.md §Test manifest`, `core/ENGINE-PLAN.md §2` (engine-контракты).

Если документ ниже противоречит `CLIENT-UX`/`CLIENT-ARCH` в деталях — **приоритет у этого файла**; расхождения перечислены в §12 и должны быть исправлены в клиентских доках.

## 1. Транспорт

- Один JSON-объект на строку, UTF-8, `\n`; stdout — только протокол; диагностика/логи/traceback — stderr.
- Версия `v:1` в каждом объекте. Неизвестная версия/поле — `command.error`/`error`, не падение.
- Единый лимит кадра: **≤ 64 KiB (65 536 байт UTF-8 на строку/JSON-объект, включая `\n`)**. Diff и тела файлов через протокол не гонять — только компактные ссылки/идентификаторы (превью обрезается до лимита; при превышении — `payload_too_large`).
- Секреты, полные тела файлов, argv, env, абсолютные пути (кроме `workspace` в `start`) в события не попадают; `question.text`/`permission.reason` проходят redaction.
- **Единая модель транспорта:** один долгоживущий `harness sidecar` на активный цикл; stdin/stdout duplex JSONL; host-супервизор (Electron/Tauri) владеет процессом (без `commands.jsonl` spool в рабочей папке и без `--detach`). Для `cycle.follow` host держит ограниченный буфер на подписчика (backpressure): при переполнении допускается схлопывание/сброс **только** `heartbeat`, но никогда `question`, `permission`, `checkpoint`, `stopped`, `finished`, `error`.
- Порядок: `seq` — единственный порядок (монотонный в рамках цикла/эпохи); `ts` не сортирует. Дубликат `event_id` игнорируется; тот же `seq` с другим payload — `sidecar_protocol` (цикл останавливается, не выбирать молча).

## 2. Общий конверт события

```json
{"v":1,"event":"stage.started","event_id":"ev-000012","seq":12,"cycle":"c-1","session":"20261130-221000-ab12cd","ts":"2026-11-30T22:14:00.000Z","step":4,"agent":"root","stage_id":"fix"}
```

| Поле | Тип | Обяз. | Смысл |
|---|---|---|---|
| `v` | int | да | версия; сейчас `1` |
| `event` | string | да | каноническое имя события; `type` — только alias на входе host (см. §12) |
| `event_id` | string | да | стабильный id для дедупликации; не переиспользуется |
| `seq` | int ≥ 1 | да (для событий цикла) | монотонный номер в цикле (`cycle.started` = `1`); без дыр до terminal (`ready` — транспортный handshake вне `seq` цикла) |
| `cycle` | string | да | id цикла |
| `session` | string \| null | lifecycle | id сессии |
| `ts` | ISO-8601 | да | время события (UTC, `Z`) |
| `step` | int \| null | где применимо | номер шага |
| `agent` | string | да | `root` или id ребёнка |
| `stage_id` | string \| null | где применимо | текущий этап |
| `partial` | bool | только итог/terminal | неполный результат (`stopped`, `finished`, `child.finished`, `error {fatal:true}`); в обычных событиях не передаётся |
| `aborted` | bool | только `stopped` / `step.aborted` | шаг реально прерван |
| `effect` | `"none"\|"applied"\|"unknown"` | только `stopped` / `step.aborted` / `stop.deferred` | возможный side effect |

Поля конкретного события добавляются в тот же объект (top-level), но только из таблицы §5; неизвестное поле — ошибка. Вложенные объекты `stage`, `question`, `answer`, `last_checkpoint` — по §7–§9.

## 3. Команды (stdin)

```json
{"v":1,"id":"cmd-1","cmd":"start","cycle":"c-1","session":"s-1","goal":"Не терять черновики","workspace":"/home/user/project","folder_token":"sha256:0123456789abcdef","role":"lead","permission":"ask","deadline":{"kind":"minutes","minutes":60},"stages":[],"network":"denied","resume":false}
```

| Поле | Тип | Обяз. | Смысл |
|---|---|---|---|
| `v` | int | да | `1` |
| `id` | string | да | id команды; ровно один RPC-ответ (`ok:true` / `ok:false`), повтор идемпотентен |
| `cmd` | enum | да | `start\|steer\|stop\|answer\|permission\|plan.approve\|limits.update\|findings.triage\|status\|shutdown` |
| payload | — | по команде | см. §4 |

**RPC-ответ (отличается от event envelope отсутствием `event`/`seq` и наличием `id` + `ok` + `cmd`):**

```json
{"v":1,"id":"cmd-1","ok":true,"cmd":"start","result":{"cycle":"c-1","session":"s-1"}}
{"v":1,"id":"cmd-2","ok":false,"cmd":"answer","error":{"code":"question_already_answered","message":"already answered","retryable":false}}
```

В тексте планов успешный RPC-ответ (`ok:true`) именуется `command.ack`, ошибочный (`ok:false`) — `command.error`; в wire-формате поле `"event"` в RPC-ответе не используется (clean-room разделение stream-событий и command RPC). `command.ack` на `start` — после создания Session/AgentLoop, но до первого вызова модели. `finished`/`stopped` — события, не ответ на команду.

## 4. Команды и payload

### 4.1. `start`

| Поле | Тип | Обяз. | Смысл |
|---|---|---|---|
| `cycle` | string | да | id цикла (host) |
| `session` | string \| null | да | id сессии; `null` — новая |
| `resume` | bool | да | продолжить с checkpoint |
| `workspace` | string | да | живая папка; host передаёт realpath |
| `folder_token` | string | да для bridge | `sha256(realpath(workspace))`; sidecar сверяет |
| `goal` | string | да | 1..20000 |
| `role` | string | да | локальная/engine-роль |
| `permission` | `read_only\|ask\|full` | да | UI-режим; единственный источник прав (не engine-строка) |
| `engine_approval` | `careful\|ultra` | нет (вычисляется) | вычисляется строго из `permission` (`read_only`/`ask`→`careful`, `full`→`ultra`); при явной передаче с конфликтом (например, `read_only`+`ultra`) — `invalid_request`; `never` запрещён |
| `deadline` | объект | да | `{kind:"minutes",minutes:1..1440}` или `{kind:"until_stop"}` |
| `stages` | массив | нет | план этапов; пусто — implicit stage |
| `network` | `denied\|gate` | да | сеть только через gate; при `denied` (или без `network_gate`) `web_search`/`web_fetch`/`browser_*`/HTTP MCP/`skills.search` исключаются из `allowed` |
| `limits` | объект | нет | `steps/minutes/tokens/usd`; `max_turns` роли не отменяет; при `deadline.kind:"until_stop"` и `usage = Not tracked` обязателен fallback-лимит (`100` шагов / `60` мин, `D30`) |
| `plan_before_edit` | bool | нет | дефолт `false`; при `true` цикл стартует в предплане (`READ_ONLY_TOOLS`, без MCP `D29`) до `plan.ready` → `waiting_plan` → `plan.approve` (`0.5 fake` \| `3–4 core`) |
| `verification_policy` | объект | нет | policy проверок `{allowlist_sha256, max_verify_retries: 0..3}` для `VerificationRunner` (`3–4 core`; отключается при `read_only`) |

`fallback_models[]` и локальный endpoint провайдера модели не передаются через `start`/`--config` из `harness.toml` (`N2`) — они хранятся только в host `app-data` (`Settings → Model`).

### 4.2. `steer`

`{"v":1,"id":"cmd-2","cmd":"steer","request_id":"r-1","kind":"note|goal","text":"..."}`.
`request_id` — ключ идемпотентности; повтор с тем же текстом — тот же элемент, другой текст — `invalid_request`. `kind:"goal"` меняет цель только явно; тихое переключение запрещено. Применяется только на safe boundary (после tool/шага, до следующего model call). **Root-only в v0.0.2:** steer ребёнку не адресуется (`agent` ≠ root → `unsupported`), синхронный `_apply_steers` не является планировщиком.

### 4.3. `stop`

`{"v":1,"id":"cmd-3","cmd":"stop","mode":"graceful|interrupt","target":"cycle|child","child":"root.1","reason":"user"}`.
`target:"child"` — per-child stop (поздняя фаза; если не поддержан — `unsupported`, не притворяться). `graceful` — текущий tool дорабатывает; `interrupt` — CancelToken в объявленных точках, иначе `stop.deferred`. Ответ `stopped` содержит `aborted`/`effect`.

### 4.4. `answer` (канонический)

```json
{"v":1,"id":"cmd-4","cmd":"answer","question_id":"q-1","option_id":"local"}
{"v":1,"id":"cmd-5","cmd":"answer","question_id":"q-1","text":"Use the existing store"}
```

- Ровно одно из `option_id` или `text`; оба пустые/оба заданы — `invalid_answer`.
- `option_id` обязан входить в `options` вопроса; `default` не подставляется автоматически.
- Повтор того же ответа — тот же `command.ack`; другой ответ — `question_already_answered`; после stop — `question_cancelled`; после terminal — `cycle_terminal`.
- Свободный текст разрешён всегда; `options` может быть пустым (тогда только `text`).

### 4.5. `permission`

`{"v":1,"id":"cmd-6","cmd":"permission","permission_id":"p-1","decision":"allow_once|allow_session|allow_project|deny","note?":"..."}`.
`deny` — окончательный для этого запроса (`note` — опционально 1..2000 символов только при `decision:"deny"` для «Своего ответа» / атомарного `deny + steer`, запрещено при `allow_*`); `allow_*` не обходит `danger/secret` следующего действия. Истёкший/чужой id — `permission_expired`/`permission_not_found`.

### 4.6. `status`

Без payload. `result` содержит достаточно данных для полного resync UI при `follow_gap` (включая `last_seq` и полные DTO ожидающих карточек):

```json
{"cycle":"c-1","session":"s-1","state":"running","step":7,"last_seq":21,"stage":{"id":"fix","index":2,"total":3,"title":"Исправить","status":"running"},"children":[{"child_id":"root.1","role":"critic-general","state":"working","step":2}],"pending_questions":[{"question_id":"q-1","text":"Какой store?","options":[{"id":"local","label":"localStorage"}],"default":"local","why":"влияет на миграцию","step":7,"stage_id":"fix","branch":"main","source":"root"}],"pending_permission":null,"last_checkpoint":{"step":6,"ts":"..."},"waiting_on":"model","aborted":false,"partial":false}
```

- `last_seq`: int ≥ 0 — последний `seq` события, учтённого в снимке статуса (клиент продолжает `cycle.follow` с `last_seq + 1`).
- `pending_questions`: массив полных DTO вопросов (§7); `pending_permission`: полный DTO запроса разрешения (§9) или `null`.
- `summary`, `limitations`: опциональные строки, присутствуют при завершении/частичном итоге.
- `models_used`: опциональный массив использованных моделей (передаётся только в `status`, `stopped`, `finished`, никогда в `step`).
- `waiting_on`: `none\|model\|tool\|children\|question\|permission\|plan`.

### 4.8. `plan.approve` (`0.5 fake` | `3–4 core`)

`{"v":1,"id":"cmd-7","cmd":"plan.approve","plan_id":"pl-1","decision":"approve|revise","note?":"..."}`.
- Допустимо **только** при `state == "waiting_plan" && permission != "read_only"` (иначе `invalid_request` / `forbidden`).
- `decision:"approve"` делает снимок живой папки, сбрасывает pre-plan кэш `ReadTracker` и переводит цикл в `running` с рабочим allowlist; `decision:"revise"` с `note` возвращает цикл в `running (READ_ONLY_TOOLS)` без авто-утверждения.

### 4.9. `limits.update` (`0.5 fake` | `3–5 core`)

`{"v":1,"id":"cmd-8","cmd":"limits.update","limits":{"steps?":120,"minutes?":90,"tokens?":500000,"usd?":5.0}}`.
- Повышает или сужает лимиты активного/ждущего цикла только по явному действию владельца (например, после 80% `budget.warning`), с пересчётом `soft_warning_pct` (`80%`, `D8`).

### 4.10. `findings.triage` (`0.5 fake` | `4 core`)

`{"v":1,"id":"cmd-9","cmd":"findings.triage","finding_id":"f-1","action":"fix|dismiss|clarify","reason?":"..."}`.
- `action:"fix"` запрещён в `read_only`, `waiting_plan`, терминальном цикле и для `unverified_location`; передаёт только безопасную ссылку `{finding_id, safe_rel_path, line_start, line_end, note?}` (без вставки сырого текста находки или diff в доверенный `STEER_HEADER`).
- `action:"dismiss"` фиксирует причину и подавляет дубль в отчёте без мутации файлов.

### 4.7. `shutdown`

Graceful stop → checkpoint → terminal event → exit. Повторный `shutdown` идемпотентен. `SIGTERM`/stdin EOF — то же; `SIGKILL` — последний checkpoint, terminal не выдумывается.

## 5. События (канонический набор)

| `event` | Обяз. поля (кроме конверта) | Смысл |
|---|---|---|
| `ready` | `v`, `event`, `event_id` (UUID), `ts`, `sidecar_version`, `capabilities[]` | транспортный handshake **вне `EventEnvelope` и вне `seq` цикла** (без `seq` и `cycle`); `capabilities`: `ask_user\|stage\|steer\|interrupt\|permission\|follow` (`stop_all` — функция host-bridge, не per-folder sidecar) |
| `cycle.started` | `goal`, `session`, `permission`, `engine_approval`, `deadline`, `stages` | сессия создана; не успех |
| `cycle.resumed` | `from_step`, `stage` | продолжение; warning после crash |
| `cycle.recovered` | `previous_cycle`, `checkpoint`, `warning` | stale token/восстановление |
| `stage.started` | `stage` | ровно один активный |
| `stage.finished` | `stage`, `status`, `summary`, `evidence[]`, `not_checked[]`, `files[]` | закрытие этапа |
| `step` | `step`, `action`, `phase` (`started\|completed\|failed\|aborted`), `note?` | один шаг |
| `step.aborted` | `step`, `action`, `effect`, `reason` | прерванный шаг; не `passed` |
| `child.started` | `child_id`, `parent`, `role`, `goal`, `background`, `max_turns` | ребёнок |
| `child.finished` | `child_id`, `status` (`completed\|partial\|failed\|stopped`), `summary`, `stop_reason`, `partial` | итог ребёнка; alias `child.result` |
| `permission.request` | `permission_id`, `action`, `reason`, `risk`, `files[]`, `expires_at` | запрос разрешения |
| `permission.resolved` | `permission_id`, `decision`, `by` (`owner\|timeout\|disconnect`) | ответ (`timeout`/`disconnect` всегда дают `decision:"deny"`, fail-closed) |
| `question` | `question_id`, `text`, `options?`, `default?`, `why?`, `step`, `stage_id?`, `branch`, `source` | вопрос владельцу |
| `question.answered` | `question_id`, `answer`, `by` (`owner\|stop`) | ответ (таймаут с автоответом запрещён) |
| `steer.accepted` | `request_id`, `kind` | принят, не применён |
| `steer.applied` | `request_id`, `step` | применён на safe boundary |
| `checkpoint` | `step`, `path`, `reason`, `durable` | durable-запись |
| `stopping` | `mode`, `request_id`, `target` | остановка началась |
| `stop.deferred` | `mode`, `request_id`, `tool`, `effect` | interrupt невозможен; будет graceful |
| `stopped` | `reason`, `partial`, `aborted`, `effect`, `last_checkpoint`, `aborted_step?`, `models_used?` | терминальное; не успех |
| `finished` | `summary`, `partial`, `stop_reason`, `exit_code`, `stage?`, `limitations?`, `evidence?[]`, `not_checked?[]`, `models_used?` | терминальное (`evidence[]`/`not_checked[]` — компактные сводки проверок ≤ 64 KiB без сырого `tail`) |
| `plan.ready` | `plan_id`, `summary`, `files_planned[]`, `risks?[]` | план сформирован в `READ_ONLY_TOOLS`; цикл переходит в `waiting_plan` (`0.5 fake` \| `3–4 core`) |
| `arbiter.started` | `dispute_id`, `round`, `roles[]` | запуск 3-го арбитра при 2 разногласиях (`6 late`) |
| `arbiter.finished` | `dispute_id`, `verdict` (`accept_implementer\|uphold_reviewer\|needs_owner`), `summary` | итог арбитра (`accept_implementer` только при зелёном `VerificationRunner`, `6 late`) |
| `provider.retry` | `attempt`, `max_attempts`, `delay_ms`, `reason`, `provider`, `model` | повтор retryable-ошибки (`429/5xx/network/prompt_too_long`) без секретов |
| `provider.fallback` | `from_model`, `to_model`, `reason`, `owner_approved` | переход на заранее одобренную модель из `app-data` `fallback_models[]` (`owner_approved:true`) |
| `usage` | `tokens_in`, `tokens_out`, `usd?`, `tracked` | учёт токенов/стоимости (`tracked:false` при `Not tracked`) |
| `budget.warning` | `pct`, `limit_kind`, `threshold` | разовое предупреждение при 80% лимита без остановки |
| `error` | `code`, `message`, `fatal`, `step?` | ошибка; fatal → terminal |
| `heartbeat` | `step`, `elapsed_ms`, `activity` | ≤1/с; host может отбрасывать |

Host-RPC `diagnostics.bundle` (`folder:"required"` для цикла или `app`-scope), `cycle.export` (`format:"markdown"|"json"`, `4 real`, `D4`), `cycle.diff`/`cycle.rollbackPreview`/`cycle.rollback` (`target_write_seq?` — только **`6 late`** после `checkpoint-per-write`) и `mcp.testConnection` (`confirmation:"native"` + `network_gate`) живут в `bridge-contract.json` (вне `EventEnvelope` sidecar); отдельный `cycle.listActive` запрещён (используется `cycle.status({})`).

`reason` для `stopped`: `user|deadline|budget_exceeded|seconds_exhausted|verification_failed|dispute_unresolved|model_error|protocol_errors|child_crash|crash|window_close|interrupt|disconnect|shutdown` (`dispute_unresolved` — `6 late`).
`stop_reason` для `finished`: `finish|stopped|deadline|budget_exceeded|seconds_exhausted|verification_failed|dispute_unresolved|error|model_error|protocol_errors|child_crash`.
`budget_exceeded`/`seconds_exhausted` — сработал лимит, не ошибка провайдера; `model_error` — провайдер после 3 повторов; `protocol_errors` — исчерпан `MAX_PROTOCOL_ERRORS`/JEV streak; `child_crash` — ребёнок завершился `failed`/`stopped`, root не выдаёт итог за полный; `crash` — sidecar умер без terminal.
`permission.risk`: `low\|medium\|high`.

## 6. Состояния и терминальная truth table

### 6.1. `CycleState`

`idle | starting | running | waiting_plan | waiting_user | waiting_permission | waiting_children | stopping | stopped | completed | error | crashed | recovering`

- `granted` — состояние grant ledger, **не** цикл; UI не рисует «granted cycle».
- `waiting_plan` — не терминальное (`Plan-before-Edit`, `0.5 fake` | `3–4 core`); цикл держит только `READ_ONLY_TOOLS` (без MCP `D29`) и ждёт `plan.approve` без TTL и авто-утверждения.
- `waiting_user` — не терминальное; модель не вызывается; уже запущенные независимые дети могут продолжаться; новые независимые проверки не стартуют.
- `waiting_permission` — ждёт `permission` решения; `question` — отдельно.
- `waiting_children` — только если children реально выполняются; локальный `wait_children` синхронный, не выдавать очередь за параллельность.
- `crashed` — процесс умер без terminal; `recovering` — идёт resync/восстановление.

### 6.2. Truth table (тотальная функция перехода)

Каждая допустимая комбинация `(событие, reason/stop_reason, partial, aborted, effect)` отображается **ровно в одно** состояние `CycleState` (без неоднозначных пар `error/stopped`; clean-room ZCode + Hermes):

| Условие | state | partial | UI |
|---|---|---|---|
| `finished {partial:false, stop_reason:"finish"}` | `completed` | false | «Цикл завершён» |
| `finished {partial:false}` с `stop_reason` ≠ `"finish"` | `error` (`sidecar_protocol`) | true | ошибка протокола, не успех |
| `finished {partial:true, stop_reason:"finish"\|"stopped"\|"deadline"}` | `stopped` | true | «Завершён частично» / по причине, не успех |
| `finished {partial:true, stop_reason:"budget_exceeded"}` | `stopped` | true | «Бюджет исчерпан» |
| `finished {partial:true, stop_reason:"seconds_exhausted"}` | `stopped` | true | «Лимит времени исчерпан» |
| `finished {partial:true, stop_reason:"verification_failed"\|"dispute_unresolved"}` | `stopped` | true | «Проверки/спор не пройдены» (`dispute_unresolved` — `6 late`) |
| `finished {partial:true, stop_reason:"error"}` | `error` | true | «Ошибка выполнения; итог неполный» |
| `finished {partial:true, stop_reason:"model_error"}` | `error` | true | «Ошибка модели после повторов» |
| `finished {partial:true, stop_reason:"protocol_errors"}` | `error` | true | «Лимит protocol-ошибок» |
| `finished {partial:true, stop_reason:"child_crash"}` | `error` | true | «Дочерний агент упал; итог неполный» |
| `stopped {aborted:false, reason:"user"\|"deadline"\|"budget_exceeded"\|"seconds_exhausted"\|"verification_failed"\|"dispute_unresolved"\|"window_close"\|"disconnect"\|"shutdown"\|"interrupt"}` | `stopped` | true | «Остановлено» |
| `stopped {aborted:false, reason:"model_error"\|"protocol_errors"\|"child_crash"\|"crash"}` | `error` | true | «Остановлено из-за ошибки» |
| `stopped {aborted:true, effect:"none"}` | `stopped` | true | «Прервано, эффекта нет» |
| `stopped {aborted:true, effect:"applied"}` | `stopped` | true | «Прервано, шаг применён» |
| `stopped {aborted:true, effect:"unknown"}` | `stopped` | true | «Прервано, эффект неизвестен; сверьте diff» |
| `error {fatal:true, code:"model_error"\|"provider_circuit_open"\|"protocol_errors"\|"sidecar_protocol"\|"forbidden"\|"internal"\|...}` (любой fatal-код из §10) | `error` | true | причина по `code`, resume (`paused` не используется) |
| `waiting_children` | `waiting_children` | false | «Дети работают»; не terminal |
| `child.finished {status:"failed"\|"stopped"}` | root продолжает или terminal | true у ребёнка | ребёнок не `completed`; root без `finish partial:false` не успех |
| `child.finished {status:"completed", partial:false}` | root продолжает | false | только ребёнок, не весь цикл |
| exit без terminal (`crash`) | `crashed` | true | «Связь потеряна; checkpoint N» |
| hard kill | `crashed` | true | «Процесс завершён принудительно» |
| close с checkpoint | `stopped` | true | «Закрытие; последняя точка N» |
| close без checkpoint | `crashed` | true | предупреждение, не «пауза» |

`completed` невозможно без `finished partial:false` **и** `stop_reason:"finish"`. `stopped`/`error`/`crashed` никогда не «успех». `waiting_children` — не terminal и не успех. `child_crash` даёт `error` (и не делает root `completed`). `budget_exceeded`/`seconds_exhausted` — лимиты (`stopped`), `error`/`model_error`/`protocol_errors`/`child_crash` — terminal `error`; ни один не выдаётся за `completed`. Нелегальный переход состояния в sidecar — ошибка инварианта `sidecar_protocol`.

### 6.3. `aborted`/`effect`

- `graceful`: текущий tool дорабатывает; `aborted:false`, `effect:"none"`; checkpoint.
- `interrupt`: если tool прерываем — `aborted:true`; `effect:"none"` до commit, `"applied"` после commit, `"unknown"` если результат неизвестен.
- `stop.deferred`: interrupt запрошен, но tool не прерываем; затем graceful; `aborted` только если реально прерван.
- Прерванный шаг — `step.aborted`, не `step.completed`/`passed`.

## 7. `question` и `options` (канонический)

Фазы: UI/fake-core обязан показывать `question` в фазе 0.5; реальный engine получает `ask_user` в поздней фазе 6 v0.0.2 (`SCOPE.md §1`). Поля `question_id` и `questions.jsonl` обязательны.

```json
{"v":1,"event":"question","event_id":"ev-14","seq":14,"cycle":"c-1","session":"s-1","ts":"...","step":7,"agent":"root","question_id":"q-1","text":"Какой store?","options":[{"id":"local","label":"localStorage"},{"id":"idb","label":"IndexedDB","description":"offline"}],"default":"local","why":"влияет на миграцию","stage_id":"s2","branch":"main","source":"root"}
```

- `options` — опционально: либо отсутствует/пусто (только свободный текст), либо 2..4 объекта `{id,label,description?}`; `id` уникален, `label` 1..200.
- `default` — **id** опции, не индекс; только предвыбран, никогда не отправляется сам; `default` вне options — protocol error.
- `answer` — ровно `option_id` или `text` (§4.4).
- `question_id` уникален в цикле; повтор `ask_user` с тем же id/payload идемпотентен; другой payload — protocol error.
- `source` — `root` или id ребёнка; критики/клиенты `can_ask_user:false` не задают вопрос.
- `waiting_user` — только зависимая ветка; уже запущенные дети продолжаются; новые независимые проверки не создаются (честная граница v0.0.2).
- Очередь: FIFO, один активный; остальные `+N more waiting`. `pending_questions` — список id в checkpoint; сами вопросы — `questions.jsonl` (append-only, atomic/fsync) в session-dir, **не** второй checkpoint.
- Close/stop: вопрос `cancelled`, `partial:true`, не терять; resume пере-эмитит pending, ответ идемпотентен.
- `question` не является `permission`; ответ не даёт прав и не обходит hard floor.

## 8. `stage` (канонический)

Фазы: UI/fake-core `stage.*` — фаза 0.5; реальный engine — поздняя фаза 6 v0.0.2 (`SCOPE.md §1`). Wire `done` → UI-label `passed`; `total:null` → `Этап N` без `/M`.

```json
{"id":"draft","index":2,"total":4,"title":"Drafts survive navigation","goal":"не терять текст","status":"running","roles":["critic-general"],"started_at":"...","finished_at":null}
```

- `total` — int ≥1 или `null`; `null` = неизвестно, UI показывает `Этап 2` без `/M`.
- `status`: `pending|running|done|failed|partial|aborted|skipped`; `stage.finished.status` — `done|failed|partial|aborted|skipped`.
- `done` = UI `passed`; `failed` = проверка не прошла; `partial` = не всё проверено; `aborted` = прервано; `skipped` = не начинался.
- Ровно один активный stage; `index` 1..total; пустой план — implicit `{id:"main",index:1,total:1,title:"Цикл"}`.
- Границы определяет движок/агент, не UI; UI не «нарезает» шаги по таймеру.
- `stage` — группировка, не checkpoint, не права, не бюджет. Checkpoint остаётся у `Session.write_checkpoint`; stage хранится в checkpoint v3 (`stage`, `stages`).
- Engine actions: `stage_start` (`id,title`, optional `goal`) и `stage_finish` (`id,summary`, optional `status,evidence`) — см. `core/ENGINE-PLAN.md §4`; одного действия `stage` в engine нет.
- Resume: stage N из checkpoint, без «фантомного» stage; старые v1/v2 читаются без stage.

## 9. `permission` (канонический)

```json
{"v":1,"event":"permission.request","event_id":"ev-20","seq":20,"cycle":"c-1","session":"s-1","ts":"...","step":8,"permission_id":"p-1","action":"write","reason":"запись вне папки","risk":"high","files":["src/a.ts"],"expires_at":"..."}
{"v":1,"event":"permission.resolved","event_id":"ev-21","seq":21,"cycle":"c-1","session":"s-1","ts":"...","permission_id":"p-1","decision":"allow_once","by":"owner"}
```

- UI-режимы: wire-enum `read_only|ask|full`, default `ask`, UI-label для `read_only` — «read-only»; `never` отсутствует; `Local`/«Локально» — не режим и не состояние.
- Engine mapping: `read_only → careful + READ_ONLY_TOOLS` (`{"read","search_files","skill_view","code_search","wait_children"}` без `write`/`spawn`/сети/MCP, `D29`); сетевые действия `web_search`/`web_fetch`/`browser_*` и HTTP-хуки (`D28`) в цикле регулируются жёстким запретом / `network-gate`; `ask → careful`; `full → ultra`; `engine_approval` выводится строго из `permission` (`read_only + ultra` отклоняется как `invalid_request`); hard floor всегда.
- `allow_once|allow_session|allow_project|deny`; `allow_project` хранится в `app-data` по `folder_token` с TTL **7 дней** и ручным отзывом в Settings (`D22`); `deny` не обходится. Default TTL (`expires_at`) запроса `permission.request` — **120 с**; истечение `expires_at` (или обрыв канала) всегда разрешается как `permission.resolved {decision:"deny", by:"timeout"|"disconnect"}` (fail-closed).
- `permission` ≠ `question`: не отправлять `answer` вместо `permission`.

## 10. Ошибки

| `code` | Когда |
|---|---|
| `invalid_request` | схема/поле/значение |
| `unknown_command` | неизвестный `cmd` |
| `unknown_field` | неизвестное поле (strict) |
| `payload_too_large` | > 64 KiB (65 536 байт UTF-8 на кадр) |
| `steer_queue_full` | очередь `steer` переполнена (> 32) |
| `cycle_active` | второй цикл на папку |
| `cycle_not_found` | цикл не найден в registry/sidecar |
| `cycle_terminal` | команда после terminal |
| `cycle_busy` | token занят |
| `checkpoint_unreadable` | checkpoint отсутствует/повреждён при `resume` |
| `grant_missing` / `grant_consumed` / `grant_stale` / `grant_expired` | grant |
| `question_not_found` / `question_already_answered` / `invalid_answer` / `question_cancelled` | answer |
| `permission_not_found` / `permission_expired` / `permission_already_resolved` | permission |
| `forbidden` / `folder_required` | папка/права/secret |
| `model_error` / `provider_circuit_open` | отказ провайдера после повторов / открытый per-sidecar circuit breaker без одобренного fallback (`state:"error"`) |
| `sidecar_unavailable` / `sidecar_protocol` | запуск/seq/gap/duplicate payload |
| `follow_gap` | replay с дырой; UI resync через `status` |
| `unsupported` | команда не поддержана (например, per-child stop) |
| `internal` | прочее; не выдавать за успех |

## 11. Contract test (обязательный)

**Цель:** один golden corpus, который читают Python и TypeScript; расхождение = падение.

- Общие фикстуры: `harness-app/tests/fixtures/protocol/*.jsonl` (planned path): `commands.jsonl`, `events.jsonl`, `invalid.jsonl`, `answers.jsonl`, `aliases.jsonl`.
- Python: `harness/tests/test_protocol_contract.py` — парсит/эмитит `PROTOCOL.md`-схему, проверяет обязательные поля, enum, seq, `answer`, `options`, `stopped`.
- TS: `harness-app/tests/protocol-contract.test.ts` — нормализатор host принимает те же фикстуры; renderer не видит сырой stdout.
- Кейсы:
  1. envelope: для событий цикла нет `v`/`event`/`event_id`/`seq`/`cycle` → error; `ready` — отдельный handshake вне `EventEnvelope` (без `seq`/`cycle`).
  2. `type` как alias `event` только на входе host; canonical output всегда `event`; `event_id` уникален.
  3. `question.options` 2–4 объекта; `default` — id; `answer` ровно одно поле `option_id` **или** `text`; `{optionIndex}` принимается только host-ом и нормализуется, в corpus output индекса нет.
  4. `stopped` без `aborted`/`effect` → error; `completed` только `finished {partial:false, stop_reason:"finish"}`.
  5. stage `total:null` не рисует `/M`; `done`→`passed`; `failed|partial|aborted|skipped` не `done`.
  6. `seq` дубликат/дыра; `event_id` дедуп; тот же `seq` с другим payload — `sidecar_protocol`.
  7. `permission` decision enum; `never` отклоняется; `permission_id` обязателен; `expires_at` timeout → `decision:"deny"`; `read_only` отклоняет `ultra` и сеть.
  8. неизвестное поле — error, не игнор; кадр > 64 KiB → `payload_too_large`; RPC-ответ содержит `id/ok/cmd` без `event/seq`.
  9. **Canonical names:** corpus не содержит `cycleId`/`questionId`/`optionIndex`/`interrupted` в output; `cycle`, `question_id`, `option_id`, `aborted` обязательны. Alias-вход проверяется отдельным `aliases.jsonl`.
  10. **Terminal truth table (тотальная):** `stopped`/`deadline`/`budget_exceeded`/`seconds_exhausted` → `stopped` (`partial:true`); `error`/`model_error`/`protocol_errors`/`child_crash` и любой `error {fatal:true}` → `error` (`partial:true`); `crash` → `crashed`; `finished {partial:true}` никогда не `completed`; `waiting_children` не terminal; `child.finished {status:"failed"}` не делает root `completed`; неоднозначных пар `error/stopped` нет.
  11. **Reason & resync:** `stopped.reason` и `finished.stop_reason` принимают только §5-набор; неизвестное значение — `invalid_request`, не «успех»; `question.answered.by` не принимает `"timeout"`; `status` возвращает `last_seq` и полные DTO `pending_questions`/`pending_permission` для восстановления после `follow_gap`.
  12. **Local send:** corpus/тест доказывает, что локальная отправка не порождает SSH/`task.run`/`--detach` (см. `CLIENT-ARCH` §7.6, `PLAN.md §Test manifest`).
  13. **Provider resilience & offline:** `provider.retry`/`provider.fallback`/`usage`/`budget.warning`/`limits.update` валидируются по §5/§4.9; `models_used[]` разрешён только в `finished`/`stopped`/`status` (в `step` → `unknown_field`); `model_error`/`provider_circuit_open` (fatal) отображаются строго в `state:"error"`; `network:"denied"` исключает HTTP/web-инструменты; `until_stop` + `usage = Not tracked` без fallback-лимита (`100` шагов / `60` мин, `D30`) отклоняется как `invalid_request`.
  14. **Plan-before-Edit, verification & triage:** `plan.ready` → `waiting_plan` (без TTL); `plan.approve` в `read_only` или вне `waiting_plan` → error; `verification_failed` / `dispute_unresolved` (`6 late`) → `stopped`; `findings.triage {action:"fix"}` в `read_only`/`waiting_plan`/`cycle_terminal` → error; `arbiter.*` и `target_write_seq` не ломают backward-compat ранних фаз.
- Статус: **NOT RUN**; тестов пока нет. `harness/tests/test_desktop_bridge_protocol.py` существует, но проверяет текущие 34 операции, не этот протокол.
- Обновить при v3 checkpoint: `harness/tests/test_server_children_recovery.py:465-470` сейчас ждёт отказа для version 3; должно быть: v3 принимается, v9 отклоняется.

## 12. Расхождения и aliases (статус)

| Где | Статус | Канон |
|---|---|---|
| `CLIENT-ARCH` §9.2/§9.4/§10 | **синхронизировано**: `event`, `cycle`, `question_id`, `option_id`, `aborted`, `event_id` | Этот файл |
| `CLIENT-ARCH` §15/§16 | `question.answer` — строка `option_id`/`text`; `stage_start`/`stage_finish`, events по §8 | канон |
| `CLIENT-UX` §4.3/§4.4 | `cycle`, `question.id`, options objects | совпадает с каноном; `stage.status passed` → `done` в wire, UI label `passed` |
| `CLIENT-ARCH` §9.4 | `child.finished` | канон; `child.result` — alias только на чтении |
| `CLIENT-ARCH` §9.4 | `stopped.aborted` | канон; `interrupted` — alias только на чтении host |
| `ENGINE-PLAN` §2.1 | `event`, `event_id`, `seq`, `cycle`, `session`; `v:1` | совпадает |
| `ENGINE-PLAN` §3.1 | options strings, `default` string | канон — objects `{id,label}`; strings нормализуются в `{id: s, label: s}` |
| `ENGINE-PLAN` §8.1 | `questions.jsonl` | канон в `ENGINE-PLAN` и `CLIENT-ARCH`; имя одно — `questions.jsonl` |
| `FUNCTIONAL` §3.1 | `options` 2–4, `default` | канон; `id` — option id, не индекс |

**Правило:** sidecar всегда выдаёт канон; host может принимать aliases (`type`, `cycleId`, `questionId`,
`optionIndex`, `interrupted`) только на входе/чтении, но нормализует до передачи в renderer; renderer
видит только канон. `type` — дискриминатор host RPC, не поле события. После правки CLIENT-ARCH
расхождений по перечисленным полям нет; остаются только aliases на входе.

## 13. Что не входит

- Сетевой/HTTP протокол, SSH, серверный `task.run`, удалённый рой. **Local send** не использует
  `task.run`/SSH/`--detach`: он идёт только через `cycle.start` → sidecar; серверный путь — явный
  `LATE-02`, не fallback (см. `client/CLIENT-ARCH.md §7.6`).
- Второй checkpoint, второй формат очереди вопросов, `checkpoint.json` в `.harness/cycles/<id>/`.
- `never` как режим; скрытый `full`; auto-submit `default`; таймаут с автоподстановкой ответа.
- Обещание мгновенного interrupt синхронного Python-tool; hard kill не выдаётся за graceful.
- Реализация: всё выше — контракт, пока нет кода и проходящих тестов.
