# Sqwidix v0.0.2 — архитектура цикла

**Статус:** план. Код цикла не реализован, тесты v0.0.2 не запускались. Документ описывает, как соединить существующий локальный `harness` с UI Sqwidix, а не как подключить удалённый рой. Факты о текущем engine даны с `path:line`; всё остальное — целевое. Единый scope — `SCOPE.md`; сообщения — `PROTOCOL.md`; блокеры — `SECURITY-BLOCKERS.md`. Поздние работы — **«v0.0.2, поздняя фаза»**, не «v2».

## 1. Что есть сейчас

- Локальный запуск: `harness run --offline --json --workdir DIR --resume SESSION --role coder`.
- `AgentLoop` (`harness/src/harness/loop.py:183`) умеет: шаги, stop, checkpoint, compaction, spawn детей, hooks, память.
- `actions.py` содержит 13 действий: `read/write/search_files/browser_*/web_search/web_fetch/spawn/wait_children/jev_ask/finish`. **`ask_user` нет**; `jev_ask` — вопрос к JEV-классификатору, не владельцу (`actions.py:39`, `loop.py:717-721`).
- Локальные роли в `children.py:15` — только `lead`, `coder`, `researcher`, `browser`; `spawn` принимает только их (`children.py:67`). Тот же хардкод используется в `loop.py:190,258,438,813,847,929`, `server_children.py:129`; `server_runtime.py:41` — `SERVER_ROLES = ("coder","researcher")`; `cli.py:176,701,1225` (`--role` не передаётся в `run_task()`, падая в `role="lead"`, а `sessions resume` хардкодит `role="coder"`); `offline_worker.py:73,246` (`parity_client.py:95` — мёртвый список без создания задач, не runtime call site). Дополнительно `loop.py:838` при `deps.children is not None` добавляет `spawn`/`wait_children` любой роли, `ServerChildren.spawn` (`server_children.py:113,126-151`) игнорирует `self._rights`/`allow_write`, а `loop.py:189-191,842-843` подменяет модель через `mini_route`. **Registry во всех call sites отсутствует.**
- `system_prompt()` (`loop.py:96`) — общий промпт по роли и набору инструментов, требует ровно один JSON-action; **файлы `roles/*.md` в локальный `AgentLoop` не загружаются**.
- `roles/manifest.json` — только `server_roles`: 38 записей `{file,source,bytes}`, `source: backend/swarmdeck/agents/prompts/...`; это не локальный реестр.
- `roles/reviewer.md` — серверный промпт (`kind: server-role`), ожидает `finish` с объектом `review` и `jev.ask`; это не локальная роль и не совместимо с `system_prompt()` без адаптера.
- `roles/rooms/self-dev/client-ux.md` и `client-reliability.md` — отдельный `self_dev` flow, не общий реестр. При этом `self_dev.py:51` ищет промпты в `roles/self-dev`, которого в репозитории нет; путь `roles/rooms/self-dev` — фактический, но не тот, что читает код.
- `task.run` в `bridge-contract.json` — `run --json --detach --config ... --key-file ... --known-hosts ... -`, `ssh: true`; это **не** локальный путь. В контракте 34 операции, `cycle.*` нет.
- Текущая Studio (`studio.tsx:126`) показывает `permissionMode: t("Local","Локально")`; это локализованная строка, не enum; реальных режимов прав нет. Renderer общается с main только через `preload/index.ts` (`rpc`/`onEvent`), процесса не запускает.
- `LocalPort.write` (`tools.py:216-231`) — `write_text` + `chmod 0600`, без temp/fsync/hash и secret-guard; `Deps.approval_mode` по умолчанию `never` (`loop.py:801`), `needs_confirmation` для `never`/unknown возвращает `None` до hard floor (`safety.py:119-136`).

**Вывод:** нужен постоянный локальный sidecar, реестр локальных ролей `roles/local/*.md`, отдельные bridge-операции `cycle.*` и security-gate. Нельзя просто добавить кнопку в UI.

## 2. Целевая схема

```
Sqwidix client (React Studio)
  │  IPC (start/steer/stop/status/answer/permission) — только типизированные RPC
  ▼
Electron/Tauri wrapper (host + sidecar supervisor)
  │  долгоживущий процесс + duplex JSONL stdin/stdout; argv только из bridge-contract.json (без spool/detach)
  ▼
Harness core sidecar (Python, local)
  │  AgentLoop / Session / Children / Hooks / Compaction / CycleRegistry
  ▼
живая папка проекта + session-dir (checkpoint) + .harness/cycles/<cycle_id>/ (snapshot metadata, ledger; при read_only — в <session.dir>/cycles/<folder_token>/<cycle_id>/, без записи в workspace)
```

- **Обвязка — на клиенте:** окно, чат, задачи, субагенты, permissions broker, настройки (ровно 10 разделов с вложенной секцией `Project Memory` в `Data`), diff. Смена MCP/Hooks/Skills trust во время активного цикла блокируется/откладывается до следующего цикла.
- **Ядро — в Harness:** loop, tools (`ToolPassport`), sessions, checkpoint, compaction, роли, cycle token/ledger, `HookEngine` (per-`agent_id` изоляция), `SkillLoader`/`skill_view`, Project Memory и MCP-клиент (`stdio` в отдельной `pgid` + `env_clear()`, `http` через `network_gate`).
- Sidecar — локальный процесс, не сеть. По умолчанию `--offline`. Оси офлайн-деградации (`[0.5 fake | 1..5 core (1, 3–4)]`): (a) `start.network="denied"|"gate"` исключает `web_search`/`web_fetch`/`browser_*`/HTTP MCP/`skills.search` при `denied` или отсутствии `network_gate` (`N5`); (b) модель — облачная, явно заданный в `app-data` (`Settings → Model`, `confirmation:"native"`, не из `harness.toml`/`N2`) loopback-only локальный endpoint с запретом HTTP-редиректов в `HttpModel` (изолирован от `network_gate`), либо `fake-core` (`0.5`); при обрыве облака без локального fallback — `state:"error"` (`model_error`) с checkpoint, без тихого падения в `fake-core`/`task.run`/SSH.
- Серверный режим — только явный выбор; решение владельца сохранено в v0.0.2 (поздняя фаза, opt-in).
- Renderer не запускает Python напрямую; main process владеет процессом и пересылает события. Это уже так: `preload/index.ts:1-15` не даёт `exec/fs/child_process`, `runner.ts` делает `spawn(executable, built.argv, {shell:false})`.
- **CLI-first:** сначала собираются безопасный Python CLI-цикл и `harness sidecar` (Фазы `1 → 2 → 2.5 → 3a`), затем desktop host security/bridge (`3b`) и GUI Sqwidix поверх рабочего sidecar (`4`); `fake-core` (`0.5`) остаётся офлайн test driver для UI.
- **Субагенты:** по умолчанию фоновые, `maxTurns≈4`, вложенность off; роль может переопределить `max_turns`/`background`; implementer/arbiter — foreground. `max_turns` должен маппиться в `Limits.steps`; сейчас mapping отсутствует.
- **Tauri:** второй host (`src-tauri/src/*.rs`) обязан иметь тот же контракт, grant, отсутствие argv/env и close-checkpoint; parity-тестов нет — блокер `SECURITY-BLOCKERS.md §1 B7`.

## 3. Протокол sidecar

**Канон — `PROTOCOL.md`.** Ниже только сводка; при расхождении приоритет у `PROTOCOL.md`.

Один JSON-объект на строку, `v:1`. Команды (stdin):

```json
{"v":1,"id":"1","cmd":"start","cycle":"c1","goal":"Не терять черновики","workspace":"/path","role":"lead","permission":"ask","deadline":{"kind":"minutes","minutes":60},"network":"denied","resume":false}
{"v":1,"id":"2","cmd":"steer","request_id":"r1","kind":"note","text":"Сейчас только мобильная версия"}
{"v":1,"id":"3","cmd":"stop","mode":"graceful","target":"cycle"}
{"v":1,"id":"4","cmd":"status"}
{"v":1,"id":"5","cmd":"shutdown"}
{"v":1,"id":"6","cmd":"answer","question_id":"q1","option_id":"local"}
{"v":1,"id":"7","cmd":"permission","permission_id":"p1","decision":"allow_once"}
```

`engine_approval` выводится строго из `permission` (`read_only`/`ask`→`careful`, `full`→`ultra`; при `read_only` дополнительно отключаются `write`/`spawn`/сеть). `stop(mode="interrupt")` и `answer`/`permission` входят в v0.0.2 (поздняя фаза для engine); `answer`/`permission` не отправлять, пока соответствующие события не пришли. `target:"child"` — per-child stop (поздняя фаза; если нет — `unsupported`).

События (stdout): `ready`, `cycle.started`, `cycle.resumed`, `cycle.recovered`, `plan.ready`, `stage.started`, `stage.finished`, `step`, `step.aborted`, `child.started`, `child.finished`, `permission.request`, `permission.resolved`, `question`, `question.answered`, `steer.accepted`, `steer.applied`, `checkpoint`, `stopping`, `stop.deferred`, `stopped`, `finished`, `arbiter.started` (`6 late`), `arbiter.finished` (`6 late`), `provider.retry`, `provider.fallback`, `usage`, `budget.warning`, `error`, `heartbeat` (плюс команды `plan.approve`, `limits.update`, `findings.triage` — см. `PROTOCOL.md`).

- `stage.*`/`question` — события поздней фазы v0.0.2; контракт уже зафиксирован, UI на fake-core их эмулирует. Реальный sidecar не выдумывает их до работ `stage`/`ask_user`.
- `checkpoint.path` указывает на session-dir, а не на `.harness/cycles/<id>/checkpoint.json`.
- `stopped` содержит `aborted`/`effect`; `finished partial:false` — единственный путь к `completed`; `models_used[]` передаётся только в `finished`/`stopped`/`cycle.status` (никогда в `step`), `model_error`/`provider_circuit_open` (fatal) переводят цикл в `state:"error"`.

Требования:

- stdout — только JSONL (единый лимит кадра ≤ 64 KiB, тяжёлые диффы/тела файлов не передаются); диагностика в stderr.
- Каждый `id` команды получает RPC-ответ `{v:1, id, ok, cmd, result|error}` (в тексте планов `command.ack`/`command.error`, без поля `event`/`seq`).
- Неизвестная команда — RPC-ошибка / `error`, не падение; при переполнении буфера `follow` (backpressure, паттерн Hermes) host может схлопывать только `heartbeat`, никогда критические/терминальные события.
- При закрытии stdin sidecar делает graceful stop и checkpoint, затем выходит.
- При SIGTERM — то же; при SIGKILL — checkpoint остаётся последним, terminal не выдумывается.
- `status` возвращает `cycle`, `session`, `state`, `step`, `last_seq`, `stage`, `children`, `pending_questions` (полные DTO), `pending_permission` (полный DTO/`null`), `last_checkpoint`, `waiting_on` (`none|model|tool|children|question|permission`), `aborted`, `partial`, `summary?`, `limitations?`, `models_used?`.

## 4. Состояние цикла

Целевое (v0.0.2, включая позднюю фазу; строгий конечный автомат с тотальной таблицей вердиктов по `PROTOCOL.md §6.2`, паттерн ZCode + Hermes — нелегальный переход даёт `sidecar_protocol`):

```
idle → starting → running → waiting_user
                    │  ├→ waiting_permission
                    │  ├→ waiting_children
                    │  ├→ stopping → stopped (aborted true|false)
                    │  └→ completed / error / crashed / recovering
```

Фактически сейчас:

- `running` — `AgentLoop._run`.
- `stopping` — кооперативный `should_stop`, проверяется на границе шага и перед моделью (`loop.py:457`); текущий tool не прерывается.
- `stopped` — `stop_reason="stopped"`, `partial=True`; полей `aborted`/`effect` нет; прерванный шаг не маркируется.
- `completed` — `finish` без `partial`; `error` — провайдер/движок; checkpoint сохраняется.
- `waiting_user` — **не реализовано** (нет `ask_user`); `waiting_permission` — только проектируемый broker; `waiting_children` — есть только в серверном `ServerChildren`; локальный `wait_children` блокирует поток.
- `recovering` — **не реализовано** (`paused` не является состоянием `CycleState`: закрытие окна даёт `stopping → stopped`, ожидание ответа/разрешения — `waiting_user` / `waiting_permission`); закрытие окна сейчас `app.quit()` (`harness-app/src/main/index.ts:69-71`), Tauri close-handler нет.
- `granted` — состояние grant ledger, не цикл.

## 5. Реестр ролей

**Источник локальных ролей — `roles/local/*.md`** (новый каталог, не существующий). `roles/manifest.json` остаётся серверным и не переписывается; при необходимости рядом добавляется `roles/local/manifest.json`, но только после работы `local-roles`.

Курируемый набор (не все 38):

- `critic-general`
- `critic-adversarial`
- `reviewer`
- `security-auditor`
- `qa-engineer`
- `acceptance`
- `work-auditor`
- `decision-auditor`
- `designer`
- `client-ux`
- `client-reliability`
- `client-first-run`
- `client-impatient`
- `client-accessibility`
- `client-maintainer`
- `idea-architect`

Первые шесть промптов [работа `local-roles`, фаза 2.5]: `critic-general`, `critic-adversarial`, `reviewer`, `security-auditor`, `qa-engineer`, `idea-architect`; четыре клиентских (`client-first-run`, `client-impatient`, `client-accessibility`, `client-maintainer`) — следующая партия (фаза 2.5). `client-ux`/`client-reliability` — отдельный `self_dev` flow, не входят в 6+4. Оставшиеся 4 шаблона (`acceptance`, `work-auditor`, `decision-auditor`, `designer`) — опциональные расширения каталога для фазы 6 (вне 6+4). `implementer` (foreground writer) и `arbiter` (фаза 6) регистрируются в `SubagentRegistry` с `spawnable: false` (доступны для `cli --role`/root, не попадают в `spawn` tool schema). `reviewer` отдаёт `findings` + явный `verdict` (`pass|fail|needs-info`).

Формат роли — frontmatter + prompt:

```yaml
name: critic-general
description: ...
prompt: body
tools: [read, search_files]
read_only: true
background: true
max_turns: 4
can_spawn: false
model: inherit
inject_agents: true
can_ask_user: false
output: findings
```

- `read_only` — жёсткий запрет (двухступенчатое сужение прав, clean-room Claude + deepseek-harness): блокирует `write`, все `browser_*`, `web_*` и любые MCP-вызовы (`D29`) согласно `READ_ONLY_TOOLS = {"read","search_files","skill_view","code_search","wait_children"}`; `can_spawn: false` вычитает `spawn`/`wait_children` независимо от `read_only` (включая `implementer`).
- `model: inherit` или конкретная модель из списка моделей проекта в `config.py`; precedence `per-invocation > role > project > main` (заменяет `mini_route` в `loop.py:189-191`).
- `can_ask_user: false` для критиков/клиентов (проверяется и на root-запусках `cli --role` / `cycle.start`); `true` у основного агента только после `ask_user` (поздняя фаза). Root-оркестратор `lead` (`spawnable: false` в `SubagentRegistry`) сохраняет право `spawn`, тогда как все локальные роли в `roles/local/*.md` и дети `depth >= 1` имеют `can_spawn: false`. Slash-команды (`.harness/commands/*.md`) валидируют `role` строго по `roles/local/*.md` (без 38 серверных ролей) и применяют `effective = min(ui_permission, command.max_permission)` (поле `permission_floor` запрещено). `HookEngine` (`hooks.py:126,201-212`) изолируется per-`agent_id`/lock, ограничивая `_consecutive_stop_blocks` (cap `3` на агента), чтобы дети не ломали счётчик родителя, а `PreToolUse.updated_input` обязан перепроходить `actions.validate() → allowlist → secret_paths/N2 → hard floor → confirm → JEV` (`B1`) + обновление UI `label`.
- `inject_agents` (алиас на чтение `inject_agents_md`) — подмешать `AGENTS.md` через `O_NOFOLLOW`, `redact()`, лимит 16 KiB и обёртку `<untrusted_content>` вне `role:"system"`.
- `prompt: body` — обязательный маркер (единый источник в `.md`); **`prompt_file` запрещён в v0.0.2**. Битый frontmatter/неизвестная роль дают явную ошибку, без fallback.
- `max_turns` — дефолт 4, не потолок; обязан маппиться в `Limits.steps` (внутри `_run_child`/`_build`/`ChildTransport.spawn`, с учётом `_final_turn` и переводом `steps` в `partial` без breakage-репорта).
- `background` — дефолт `true`; локальный `spawn` ставит ребёнка в очередь до `wait_children`; `max_children` имеет per-batch семантику; не выдавать очередь за параллельное выполнение.
- Язык по умолчанию — English; UI локализуется, вывод роли следует языку пользователя; машинные поля (`severity`, `location`, `evidence`) — English.

## 6. Как роли попадают в AgentLoop

Сейчас `system_prompt(role, allowed)` не читает файлы, а `Shared.read_tracker`/`Shared.memory` нарушают изоляцию детей. Нужно:

1. `SubagentRegistry.load(roles_dir)` — читает `roles/local/*.md` и frontmatter (без fallback на `roles/deploy/verification/` и `roles/rooms/self-dev/`).
2. **3-слойный промпт-кэш и изоляция субагентов (clean-room Hermes):** `AgentLoop` получает `role_prompt: str | None`, `allowed`, `model`, `max_turns`. `messages[0]` замораживается (`stable`: базовый контракт + `РОЛЬ (<name>)` / `КОНЕЦ РОЛИ (<name>)`), а `context`/`volatile` (`AGENTS.md`, индекс `SKILL.md` `name+description` с бюджетом `~20k` символов и усечением на границе слова, ленивое тело через `skill_view` и замороженный на старт хода/`context_epoch` снимок Quote-Verified Project Memory) выносятся в отдельное сообщение после `messages[0]` в экранированном `<untrusted_content>`. Для `read_only`/независимых субагентов `Shared.memory` отключается (`None`), а `root` в `permission:"read_only"` заблокирован от вызова действия записи памяти (`ActionSpec` вне `READ_ONLY_TOOLS`). `skill_view` входит в `READ_ONLY_TOOLS` и `ToolPassport` (`readOnly:true, concurrentSafe:true`); кэш повторного чтения скилла ключуется по `(agent_id, context_epoch, name, sha256)` и сбрасывается при `_compact()`/`CLEARED`, а доверие проектных скиллов проверяется по `sha256` манифеста (`SKILL.md` + каждый `linked_path`). `ReadTracker` ключуется по `(agent_id, context_epoch)`.
3. Промпт обязан быть action-first JSON (`finish`), иначе роль не подключается; `Report`/`ChildReport` (`children.py:30-35`) и `wait_children` получают отдельное поле `report` (в `actions.validate` принимается `str | dict`, без затирания через `limitations`).
4. `ChildManager` получает registry и разрешает `spawn(role)` только из него; в `loop.py:838` `spawn`/`wait_children` добавляются только при `can_spawn and not read_only`, а `ServerChildren.spawn` (`server_children.py:113,126-151`) применяет `parent_rights`/`allow_write`; `max_turns` → `Limits.steps`.
5. `AgentLoop._run_child` создаёт ребёнка с `role_prompt`, `read_only`, `max_turns` и отдельным `ReadTracker`/`memory=None`.
6. `spawn` в tool schema перечисляет доступные background-роли из registry, а не хардкод `ROLES` (`children.py:15`).
7. **Все runtime call sites:** `children.py:15,67`, `loop.py:190,258,438,813,838,847,929`, `server_children.py:113,126-151`, `server_runtime.py:41`, `cli.py:176,701,1225`, `offline_worker.py:73,246` (без `parity_client.py:95`). Один registry, один список; иначе роль существует, но не запускается.

Без этого `critic-general` останется просто файлом. Поведенческие тесты: known-bug fixture (`clean_repo` negative control), read-only, JSON `finish`, отсутствие `ask_user`, prompt injection, `РОЛЬ (` в prompt.

## 7. Steer, stop и cycle token

- `steer` кладёт сообщение в очередь; `AgentLoop` применяет его на безопасной границе (после tool/шага). В текущем engine есть `SteerTransport` и `_apply_steers`; локальный `run` их не использует — нужен sidecar/LocalSteerTransport с durable `steer.jsonl`. **Root-only и синхронно** в v0.0.2: steer ребёнку не адресуется.
- `stop(mode="graceful")` ставит флаг; цикл завершает текущий шаг, пишет checkpoint, отдаёт `stopped` с `aborted:false`.
- `stop(mode="interrupt")` — **v0.0.2, поздняя фаза**: CancelToken, `step.aborted`, `aborted:true`, `effect:none|applied|unknown`; если синхронный tool не прерывается — `stop.deferred`, затем graceful. UI не обещает «прервать сейчас», пока work item не закрыт.
- `stop` не убивает child: `ChildManager.wait_children` делает `join` (`children.py:113-155`), per-child cancel нет. Это блокер `SECURITY-BLOCKERS.md §1 B5`. В `waiting_user` поток не блокируется синхронным `wait_children`, чтобы `answer` и `stop` обрабатывались сразу.
- `status` возвращает `cycle`, `session`, `state`, `step`, `last_seq`, `stage`, `children`, `pending_questions` (полные DTO), `pending_permission` (полный DTO/`null`), `last_checkpoint`, `waiting_on` (`none|model|tool|children|question|permission`), `aborted`, `partial`, `summary?`, `limitations?`, `models_used?`.
- **Cycle token/ledger:** `CycleRegistry.claim/heartbeat/release/recover_stale` и `EventLedger` (append-only `events.jsonl`, `seq`, `event_id`) — `core/ENGINE-PLAN.md §8`. Владение арендой определяется по `flock` (на постоянном `active.lock` per-`folder_token`) + `(pid, start_time, owner_nonce)`, а **не** по паузе `heartbeat > 30с` (паттерн Hermes + Antigravity: `ModelConfig.timeout = 120s` и `wait_children` могут молчать дольше 30 с без потери цикла); при восстановлении мёртвого токена старый переводится в `abandoned`. Порядок локов: `CycleRegistry` → `HandoffStore` (`run_task`/`resume_task` вызывают `CycleRegistry.claim()` строго **до** `HandoffStore.claim()`). Для `read_only` каталог цикла выносится в `<session.dir>/cycles/<folder_token>/<cycle_id>/`. Межпапочный индекс активных циклов `<session.dir>/active-cycles.json` (без второго `<appData>/cycles.json`) имеет **единственного писателя — host-супервизор** (атомарная запись под host-локом, исключая гонку `flock` между Python и Node/Rust); sidecar пишет только per-folder `active.lock`/`token.json`. В мультипроекте (`1..5 core (3–5)`) используется `cycle.status({})` (без `cycle.listActive`), а единый stream `onEvent` маршрутизируется в renderer-store по `event.cycle` с привязкой `permission_id` (TTL 120 с) к `(folderId, cycle)` (`cycle.follow(from_seq)` — только при reload/`follow_gap` с проверкой `folderId`); глобальный счётчик `↻ N`/`?` и кросс-папочный `Стоп`/`Стоп всех` остаются в `6 late`. Один активный цикл на проект; второй — `cycle_active`.
- `stop_after_model` (`loop.py:805`) — только локальный CLI-флаг, не общий механизм.

## 8. Файлы, workdir и откат

### 8.1. Два разных «workdir»

- `harness init --workdir DIR` создаёт `DIR/work` (workspace), `DIR/.harness/sessions` (session-dir) и `DIR/harness.toml`. Это **не** живая папка проекта, а контейнер harness-проекта.
- `harness run --workdir DIR` без `harness.toml` перебазирует defaults: `workspace.root=DIR/work`, `session.dir=DIR/sessions`; с созданным конфигом — `DIR/.harness/sessions`. Это разные layout, их нельзя смешивать.
- Bridge не использует `--workdir`: он пишет per-folder config и передаёт `--config` (`bridge.ts:97-107`), где `[workspace].root = folder.path` (живая папка) и `[session].dir = sessionDir` (глобальный каталог сессий). Это единственный поддерживаемый путь для «живой папки»; не добавлять второй.

### 8.2. Один владелец checkpoint

- `Session.write_checkpoint` (`session.py:92-100`) — сейчас пишет через предсказуемый `.tmp` + `fsync` + `os.replace` без `O_EXCL` и `fsync(dir)` (должен быть доработан в фазе 1); `CHECKPOINT_VERSION = 2`, `READABLE_VERSIONS = (1,2)`.
- Файл: `<session.dir>/<session>/checkpoint.json`. `AgentLoop._checkpoint` пишет его на `finish`, при steer, серверных детях и каждые `checkpoint_every` шагов (10 по умолчанию).
- `.harness/cycles/<cycle_id>/` (или `<session.dir>/cycles/<folder_token>/<cycle_id>/` в `read_only`) — только snapshot-манифест/ledger/токен; **не** второй checkpoint. Sidecar не вводит свой `checkpoint.json`.
- Запись `write` сейчас **не** atomic и не защищает `.env` (`tools.py:216-233`), не проверяет symlinks/containment в `search_files` (`:235-247`), а `PreToolUse` (`loop.py:740-741`) не перепроверяет `actions.validate()`/`guard` после `updated_input`; `patch.apply_*` (`patch.py:25-33,50,64,80,115,157`) вызывает `.resolve()` до `lstat`, проверяет неполный список секретов только по basename, ломает CRLF/не-UTF-8 (`errors="replace"`), пишет файлы по одному через `write_text` и не проверяет длины hunk. Это gaps; работа `atomic-write` (`1..5 core`, фаза 1) должна идти до реальных правок.
- **Целевой пайплайн редактирования (`1..5 core`: фаза 1 `atomic_write`, фазы 2–3 `edit-actions`; `6 late`: `WriteHook`):** поверх полной проверки `secret_paths` (до `.resolve()`) и `atomic_write_bytes(..., expected_base_sha256=...)` (`dir_fd` + `O_NOFOLLOW` + `st_nlink==1` + `st_dev` + `O_EXCL` + `fsync(dir)`) работают: (1) exact `SEARCH/REPLACE` (строго 1 совпадение; 0 или ≥2 → `NotFoundError`/`AmbiguousMatchError`); (2) multi-file `unified_diff` (валидация длин hunk, контекстных строк и неперекрытия, сборка всех файлов до атомарной записи, сохранение CRLF/UTF-8, отказ на бинарных); (3) контролируемый `fuzzy anchor recovery` (только при 0 точных совпадений: trailing whitespace и уникальный сдвиг ±N строк при 100% уникальном совпадении обоих edge-контекстов и валидном `base_sha256`; нормализация отступов для `.py`/`.yaml`/`.yml`/`Makefile` запрещена; при успехе в observation добавляются `fuzzy_matched: true` и нормализованный diff; при ≥2 кандидатах или конфликте хэша — fail-closed, 0 байт на диск). При `write`/`patch`/`rollback` и `fs_epoch` хэши Quote-Verified Project Memory перепроверяются (расхождение → `stale`), а смена trust/конфига MCP и Hooks во время активного цикла заблокирована/отложена до следующего цикла.
- Per-write checkpoint/write journal (`WriteHook`, `writes.jsonl`, `write_before/write_after`) — **v0.0.2, поздняя фаза (`6 late`)** (`core/ENGINE-PLAN.md §7`): поля `write_seq`, `last_checkpoint_reason`, resume warning при unresolved intent; требует `atomic-write`.
- Checkpoint v3 для stage — поздняя фаза: поля `stage`, `stages`, `pending_questions`, `write_seq`, `last_checkpoint_reason`, `aborted`, `abort_effect`, `aborted_step`; старые v1/v2 читаются. `test_server_children_recovery.py:465-470` обновить: v3 принимается, v9 отклоняется.
- Откат: только если текущий hash = `result hash`; иначе 3-way конфликт. `TurnCheckpointStore`/shadow git можно переиспользовать как идею, но нужен единый snapshot цикла.
- Исключения: `.env`, ключи, `.git`, `node_modules`, symlink, ignored; список виден.

## 9. UI-контракт

- Composer: `+ → Цикл`; текст `вруби цикл`.
- Карточка: цель, срок/до стопа, скилл, роль, доступ (enum), снимок, Start.
- Статус: шаг/этап, таймер, `Active N`, `Completed`, `Stop subagent`, `Стоп`. `этап N/M` — только если sidecar прислал `stage`; на fake-core эмулируется, на реальном engine — поздняя фаза.
- Settings → Subagents: полный редактор (список, prompt, tools, model, inject AGENTS, Save/Delete) — на fake-core.
- Вопросы — карточка `ask_user` входит в v0.0.2 (поздняя фаза для реального engine); целевая approval-карточка (`PermissionCard`) использует 4 scope (`allow_once|allow_session|allow_project|deny` + `note` при `deny`) поверх engine `confirm` (`DESIGN.md §4`, `PROTOCOL.md §4.5`). `question`/`waiting_user` — по `PROTOCOL.md §7`.
- Итог — карточка (`CycleSummaryCard`) + экспорт (`cycle.export`, `[0.5 fake | 4 real]` после закрытия `D4`, без записи в `workspace`); непроверенное/`partial`/`aborted` помечаются. Бейдж движка (`Fake core` | `Local engine`) отделён от статуса сети/провайдера (`Network: denied` | `Provider offline (network error)`); формулировка `Local model · Offline` запрещена (`CLIENT-UX.md:377`).
- **Классификация проверок и карточки результатов (`0.5 fake` | `1..5 core` фаза 4 UI | `6 late` `interrupt`):** нейтральные карточки результатов (`CycleStatusCard`, `FindingsCard`, карточки чтения/диффа/поиска/терминала с явным флагом `truncated` и без утечки host-полей) показывают чипы исхода `real_fail | timeout | infra | flaky`, ссылку на `artifact_id` и метку `fuzzy_matched`. В фазе 4 реальные данные поступают из `evidence[]` и `not_checked[]` sidecar (`PROTOCOL.md §5`, кадр `≤ 48–64 KiB`, строго без сырого `stderrTail`/`tail` по B4 — только `{check_id, status, exit_code, error_code, artifact_id}`). При `infra` UI не предлагает автоповтор правки и выделяет `not_checked[]`; при `flaky` итог не подсвечивается чистым «зелёным» без пометки нестабильности; кнопка `interrupt` активного раннера остаётся в `6 late`.

## 10. Тесты

- Sidecar protocol: start/steer/stop/status/answer/permission/shutdown, неизвестные команды, JSONL; канон — `PROTOCOL.md §11`; файл `test_sidecar_protocol.py`.
- Roles: registry load, read-only, spawn allowed/denied, prompt injection, model override, `max_turns`→`Limits.steps`; 6+4 промпта + known-bug fixtures.
- Stop: один `cycle.stop` из composer/header/sidebar/global; graceful, checkpoint, resume after kill -9; interrupt — поздняя фаза с capability/`aborted`/`effect`; `test_stop_interrupt.py`.
- Steering: сообщение применяется на границе, не рвёт запись; `test_sidecar_steer.py`.
- Files: snapshot/rollback/conflict, atomic write, hash, `.env` deny; планируемые тесты (`NOT RUN`): `test_atomic_write.py` (`test_patch_atomic_write`, `test_search_replace_ambiguous_rejected`, `test_fuzzy_anchor_unique_context_and_hash_guard`, `test_fuzzy_rejects_python_indent_shift_and_crlf_preserved`, `test_stale_read_guard_blocks_externally_modified_file`, `test_patch_large_file_via_slice_and_parallel_read_race`), в `6 late` — `test_checkpoint_on_write.py`.
- Tools, `ReadTracker` и Verification (`NOT RUN`, модули `ToolPassport`/`VerificationRunner`/`atomic_write`/`CycleStatusCard` ещё не реализованы, `B1–B7`/`N1–N7` `OPEN`): `test_tool_passport_and_scheduler.py::test_parallel_readonly_and_serial_destructive` (внести в `PLAN.md §Test manifest`), `test_subagent_behavior.py::test_result_budget_host_isolation`, `::test_read_tracker_invalidated_on_write_and_compact`, `test_verification_loop.py` (`test_verify_run_denied_in_read_only_and_arg_injection`, `test_runner_tail_truncation_and_redaction`, `test_failure_classification_infra_flaky_timeout_real`, `test_killpg_cleans_process_tree`), `test_repeated_failure.py`, `test_protocol_contract.py`.
- Permissions: matrix wire-enum `read_only|ask|full` (default `ask`, label `read-only`, `Local` — не режим) × actions × JEV × hooks; `never`/unknown fail-closed; сеть без network-gate не проходит; `verify_run` запрещён в `read_only` и до `plan.approve`.
- Расширения экосистемы (`NOT RUN`, модули не реализованы, `B1–B7`/`N1–N7` `OPEN`): `test_skills_progressive.py`, `test_hooks_lifecycle.py`, `test_permissions_matrix.py` (`test_pre_tool_use_revalidates_hard_floor`, `test_hook_failure_fails_closed`, `test_hook_allow_cannot_skip_confirm_or_hard_floor`), `test_project_commands.py`, `test_mcp_safety.py`, `test_project_memory.py`, `test_network_gate.py::test_skills_marketplace_ssrf_blocked`, UI-тесты `settings-skills.test.tsx`, `settings-hooks.test.tsx`, `slash-commands.test.tsx`, `settings-mcp.test.tsx`, `settings-data-memory.test.tsx`, `e2e/cycle-commands.spec.ts`.
- Bridge: `cycle.*` allowlist argv, grants (включая отсутствие `folderId`), preload surface; E2E «renderer не запускает процесс»; Electron↔Tauri parity; диагностический бандл и экспорт (`NOT RUN`): `test_diagnostic_bundle.py`, `test_redaction.py`, `bridge.test.ts::diagnostic_bundle_redacted_no_cli_path`, `test_cycle_export.py`, `e2e/cycle-result-export.spec.ts`.
- Провайдер, офлайн и мультипроект (`NOT RUN`): `test_provider_resilience.py`, `provider-failover.test.tsx`, `test_offline_degradation.py`, `offline-degradation.test.tsx`, `multiproject-rail.test.tsx`, `bridge.test.ts` (и для `6 late` — `test_global_stop.py`, `e2e/global-stop.spec.ts`).
- Cycle token/ledger: два старта → conflict; replay без потерь; kill -9.
- UI: карточки, фокус, EN/RU, global stop, `harness-app/tests/ui/cycle-status.test.tsx::verification_classification_chips`, `e2e/cycle-fake.spec.ts` — на fake-core; без сети и реальных ключей.
- Единый test manifest и статусы — `PLAN.md §Test manifest`; всё, что не запущено, — `NOT RUN`.

## 11. Порядок

1. Docs/contract + `PROTOCOL.md` (0).
2. UI cycle + subagents editor на fake-core (0.5), включая question/stage/interrupt/global stop как fake-сценарии.
3. Snapshot/atomic/rollback + permissions + network-gate (1); до sidecar/live writes; security blockers B1–B7.
4. Cycle token/ledger, steer, stop-child foundation (graceful, без interrupt), max_turns mapping (2).
5. `SubagentRegistry` + `roles/local/*.md` (6+4 промпта), registry all call sites (2.5).
6. Sidecar skeleton (долгоживущий duplex stdio) + `cycle.*` bridge, atomic grant, preload/E2E (3).
7. UI cycle на реальном sidecar (4); graceful stop/steer/close/checkpoint.
8. Reviewer (4); арбитр — поздняя фаза.
9. Lifecycle: deadline/close/recovery (5).
10. **v0.0.2, поздняя фаза:** `ask_user`, `stage`, write-hook / per-write checkpoint, `stop(interrupt)` + `aborted`/`effect`, глобальный `Стоп`, `arbiter`, `ideas`, `server-mode`, `typed findings`, `board/narrator` при потребителе (6).
11. Acceptance (7).

## 12. Bridge: `cycle.*`, grant и parity

Сейчас `bridge-contract.json` **не содержит** `cycle.*`; `task.run` — SSH/detach, для локального v0.0.2 не годится. Grant проверяется только при `folderId` (`bridge.ts:128-134`), Tauri повторяет (`src-tauri/src/bridge.rs:224`) — блокер B3. Renderer получает `cli`/`stderrTail` и может задать owner password — блокер B4.

План [работа `bridge-cycle`]:

- **Единый транспорт:** host-супервизор (`LocalFolderBridge` / `bridge.rs`) держит один долгоживущий процесс `harness sidecar --json --config ...` на активный цикл (duplex stdio JSONL, без `commands.jsonl` spool и без `--detach`). `cycle.start` запускает sidecar и передаёт полную `start`-команду по stdin; `cycle.steer`/`stop`/`status`/`answer`/`permission` мультиплексируются в stdin, а `cycle.follow` читает из ограниченного per-subscriber буфера (backpressure).
- Новые операции: `cycle.grant`, `cycle.start`, `cycle.steer`, `cycle.stop`, `cycle.status`, `cycle.follow`, `cycle.answer`, `cycle.permission`, `cycle.stopAll`, `diagnostics.bundle` (`[0.5 fake | 1..5 core (1, 3, 5)]`, host-only RPC вне `EventEnvelope`, `folder:"required"` для цикла или `app`-scope с `confirmation:"native"`, native `showSaveDialog` + `O_NOFOLLOW` + `atomic_write` `0600` без записи в `workspace`, без возврата `stderr`/host-пути в renderer и без обязательности `events.jsonl`/v3 в ф.1), `cycle.export` (`[0.5 fake | 4 real]` после закрытия `D4`, host-RPC с `folder:"required"`, `cycle` UUID, native `showSaveDialog`/redacted clipboard без записи в `workspace`, Tauri `B7` parity и Markdown/HTML escaping; в ф.1 — только `SAF-08` для `export_session_markdown`), а также host-RPC для расширений (`skills.*`, `hooks.*`, `commands.*`, `mcp.*`, `memory.*`) со строгим `folder:"required"` (`B3`), `confirmation:"native"` (`SEC-10`) для мутаций, write-only/маскированием `env`/headers (`B4`) и `network_gate` (`N5`) для `mcp.testConnection` (`confirmation:"native"`, `forbidden` при `network:"denied"`) и HTTP-транспорта; удалённый `skills.search` отключён в v0.0.2 (`SCOPE.md`), отдельный `cycle.listActive` запрещён (используется `cycle.status({})`). Для `harness sidecar` используется фиксированный argv-шаблон в `bridge-contract.json`; renderer передаёт только `folderId`/DTO, не argv/путь/env.
- Grant `cycle`: scope `folder` (folderId + draftId), TTL 15 мин, one-shot (списывается атомарно **до** `await` запуска, закрывая TOCTOU double-spend); `cycle.start` требует grant, выданный после карточки запуска; `cycle.stop` — по cycle id, принадлежащему folder; `cycle.stopAll` (в `1..5 core` только при `before-quit`, в `6 late` — кросс-папочный UI `stop_all`) обходит `<session.dir>/active-cycles.json` (единый писатель — host-супервизор). Grant-операция без folderId запрещена; единый `onEvent` привязывает `permission_id` к `(folderId, cycle)`.
- Изоляция host/env: `runner.ts`/`runner.rs` передают sidecar явный allowlist `env` (`env_clear()` вместо утечки `process.env`); `folders/<id>.toml` пишется атомарно; `stream.start` в `bridge.ts:233` обрабатывает ошибки через `.catch` (`state:"failed"`); `main/index.ts` ограничивает `file://` и `openExternal`; единый redaction применяется к stderr, `frames` и `text`.
- `preload/index.ts` не меняется по поверхности: только `rpc`/`onEvent`.
- E2E: renderer не может вызвать `child_process`/`fs`; `window.harnessDesktop` не содержит `exec/spawn`; в main единственный `spawn` — `runner.ts` (+ sidecar supervisor); неизвестная операция/параметр отклоняется `contract.ts`.
- **Tauri parity:** общий `bridge-contract.json` уже встроен (`contract.rs:10`); нет parity-тестов, единого валидатора (`contract-rules.json` против дрейфа i64/UTF-8 между `contract.ts` и `contract.rs`), close-checkpoint и license. Нужны одинаковые ошибки/grant, close, тест Electron↔Tauri; это B7, не «отсутствие контракта».

## 13. Что берём из глубокого reverse

- **Паспорт инструментов (`ToolPassport`), планировщик батчей и бюджеты вывода (ZCode 4.0 + deepseek-harness, `1..5 core`: фазы 1, 2.5, 3):** каждое действие в `ACTIONS` получает паспорт: `readOnly`, `destructive`, `concurrentSafe`, `riskLevel` (`low|medium|high`), `resultBudget` (`{strategy: head|tail|head_tail, maxBytes}`), `timeoutMs`. Поля `timeoutMs`/`concurrentSafe`/`riskLevel`/`present*` остаются строго на хосте и не утекают в модель. Планировщик объединяет смежные `readOnly && concurrentSafe` вызовы в ограниченный параллельный пул, но перед любым `destructive || !concurrentSafe` (`write/patch/spawn/verify_run`) ставит барьер: строго последовательное исполнение с проверкой `CancelToken` между вызовами, запретом `write` при живом недренированном reader-потоке (fail-closed) и фиксацией observations (и обновлением `ReadTracker`) на барьере в исходном порядке. Оверфлоу `resultBudget` проходит единый `redact()` по полному выводу, пишется атомарно в `<session>/artifacts/<artifact_id>` (`O_EXCL`+`0600`) и отдаётся с `artifact_id` через экранированный `<untrusted_content>` без абсолютных путей хоста; `PostToolUse` укладывается в тот же `_budget` + `untrusted()`.
- **Безопасный `VerificationRunner` (`1..5 core`: фазы 1, 3, 4 | `6 late`: `interrupt`):** принимает только `check_id` из allowlist `verification_policy` (`sha256` trust-gate в app-data хоста, без произвольных `args`/`cwd`/`env`), запрещён в `read_only` и до `plan.approve`; `shell=False`, `env_clear()`, изоляция дерева процессов (`process_group(0)`/`killpg(-pgid)` до `waitpid()` на POSIX, Job Object на Windows) и связь с `shutdown`/graceful уже в фазе 3. Прогресс стримится через `heartbeat` (`activity`, ≤ 1 раз / 2 с, без сырого stdout); полный redacted-лог пишется в артефакт (`0600`), в контекст модели идёт tail (≤ 2 KiB + head) в `<untrusted_content>`, в `evidence[]` для UI — только метаданные без `tail` (B4). Исходы классифицируются как `real_fail | timeout | infra | flaky`.
- **Права:** фактический engine — `allowlist → danger/secret → confirm → JEV → PreToolUse`; целевой UI — wire-enum `read_only|ask|full` (default `ask`, label `read-only`); `deny → ask → static checks → allow → mode → hook` из reverse — **не** текущий код, а ориентир. `read_only|ask|full` + session/project scope — цель; для ролей — двухступенчатое сужение и проверка `can_ask_user: false` на root-запусках.
- **Роли:** `prompt: body` + `tools` + `model` + `permissionMode` + `read_only` + `inject_agents` + `can_ask_user` + `max_turns` (`Limits.steps`). Модель: `per-invocation > role > project > main` (без `mini_route`). Registry — во всех runtime call sites.
- **Hooks (`1..5 core`: фаза 1 B1, фаза 2 lock, фаза 5 `LIF-06` 12 событий):** `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `PostToolUseFailure`, `PermissionRequest`, `PermissionDenied`, `Stop`, `SubagentStart`, `SubagentStop`, `PreCompact`, `SessionEnd`. Изоляция `shell=False`, `env_clear()`+allowlist, `start_new_session=True` + `killpg(-pgid)` по timeout (при `cycle.stop`/`before-quit` `Stop` не блокирует выход, `SessionEnd` ограничен остатком `5000 ms` close-budget), per-`agent_id` `HookEngine` + cap `3` на цикл `Stop`. Exit `2` = безусловный block (`stderr` redacted ≤ 1 KiB); `PermissionRequest`/`PreToolUse` `decision: allow` **никогда** не пропускает `hard floor`/`confirm`/`PermissionCard`/`JEV`; `onError: block` обязателен для `PreToolUse`/`Permission*`/`UserPromptSubmit`. `PreToolUse.updated_input` перепроходит `actions.validate() → allowlist → secret_paths/N2 → hard floor → confirm → JEV` + перерисовку `label` (B1); `additional_context` проходит `redact() → _budget → <untrusted_content>`; проектные хуки требуют `sha256` trust-gate (HTTP-хуки либо запрещены, либо идут через `N5`).
- **Skills (`0.5 fake` | `1..5 core` фазы 1, 2.5, 3–4):** прогрессивное раскрытие (в `context/volatile` после `messages[0]` только индекс `name+description` в бюджете `~20k` символов с усечением на границе слова), ленивое чтение через `skill_view` (включён в `READ_ONLY_TOOLS` и `ToolPassport`) тела без frontmatter/`allowed-tools` и `linked_files` в `<untrusted_content>` с `dir_fd+O_NOFOLLOW+st_nlink==1+st_dev+NFKC`, `secret_paths` deny, `redact()` и trust-манифестом `sha256` в app-data на `SKILL.md` + каждый `linked_path`; кэш привязан к `(agent_id, context_epoch, name, sha256)`; `allowed-tools` никогда не повышает права; remote `skills.search` выключен в v0.0.2.
- **Безопасный MCP-контур (`0.5 fake` Not connected | `1..5 core` фазы 1, 3–4):** строгий разбор схемы без неизвестных полей, конфиг в app-data (проектный — `sha256` trust-gate, mid-cycle мутация заблокирована/отложена), write-only/маскированные `env`/headers (`B4`), `env_clear()` (без `HARNESS_*`/ключей провайдера), `stdio` в отдельной `pgid` + `killpg(-pgid)` (`timeoutMs` 30 с), `http` и `Test connection` через `N5` (запрет `http` при `network:"denied"`). Per-server allowlist (default-deny), `mcp.<server>.<tool>`, `ToolPassport` по умолчанию `mutating, riskLevel:"high", concurrentSafe:false, destructive:true`; `readOnlyHint:true` **не** отменяет отключение всех MCP в `read_only`, `waiting_plan` и `read_only` субагентах (либо требует явный локальный `read_only_verified` opt-in). Краш → `error` (`mcp_disconnected`) без падения цикла; вывод проходит `redact()` до артефакта `0600`, обрезку inline в рамках кадра `≤ 16–48 KiB` (`≤ 64 KiB` JSONL) и `<untrusted_content>`.
- **Контекст, компакция и Quote-Verified Project Memory (Hermes + ZCode 4.0, `1..5 core`):** 3-слойный промпт (`stable/context/volatile`) с замороженным `messages[0]`, изоляцией `ReadTracker` `(agent_id, context_epoch, rel_path)` + `sha256` stale-read guard и `Shared.memory = None` у `read_only`/независимых субагентов (плюс запрет записи памяти в `permission:"read_only"` для `root`). Запись `facts.json` (`0600`) требует `ActionSpec` (вне `READ_ONLY_TOOLS`), `dir_fd+O_NOFOLLOW+st_nlink==1+st_dev+NFKC`, исключения `secret_paths` (без `read-allowlist`) + `is_vcs_or_config_path` (`N2`), `len(quote.strip())>=8`, `file_sha256`, `redact()` на **обоих** `quote` и `summary` + экранирования `</untrusted_content>`, с порогом `repeated-failure-guard` (2 отказа/ход). В промпт подаётся замороженный снимок на старт хода/`context_epoch`, при изменении файла/`fs_epoch` факты переходят в `stale` (скрываются от модели, видны в `Settings → Data` с повторным `redact()`); групповая микрокомпакция `keep-5`, защита `steer`/`restore`/`preservedSegment` и retry на `prompt_too_long` (400/413).
- **Lifecycle:** фазы, turn lease/cycle token, at-least-once ledger, checkpoint после Write/Edit, safe/unsafe rewind.
- **Субагенты:** типизированное разделение отчёта (`ChildReport.report` / выходной схемы), причины остановки и метаданных (deepseek-harness), `Active/Completed/Stop`, независимые отзывы; board/seq/cursors и narrator view ≤64 КБ — поздняя фаза v0.0.2, только при потребителе.
- **Не берём (анти-паттерны из сравнения харнесов):** раздутый реестр инструментов с JS-REPL и рассинхроном списков (ZCode 4.0: 59 слотов, 34 в сортировке, 12 методов сессий, 25 SQLite-таблиц и встроенный маркетплейс — в Sqwidix оставляем компактный единый реестр без REPL и теневых алиасов); общий меж-агентский кэш чтений и теневой Git / слепой нечёткий патч без уникального контекста, запрета сдвига отступов в Python/YAML и сверки SHA-256; многопортовый локальный HTTPS-сервер и рендер сырого HTML в UI (Antigravity); захват чужого цикла только по таймауту heartbeat и in-memory-only идемпотентность; молчаливый пропуск ошибок схемы/автоподстановку ролей и `prompt_file` как второй источник; передачу сырых путей/argv в renderer; cloud-only Jetski, pinned cert без fallback, hoplite-код/схемы без лицензии.

## 14. Лицензии и права

- `harness` (Python) — MIT (`harness/LICENSE`, `harness/NOTICE`); при копировании кода — copyright notice.
- `harness-app` — AGPL-3.0-or-later (`harness-app/package.json:7`); **файла LICENSE/COPYING в `harness-app/` нет** — до релиза добавить полный текст. UI-код нельзя переносить в MIT-часть без проверки совместимости.
- `backend` — AGPL-3.0-or-later (`backend/pyproject.toml:5`); файла LICENSE нет.
- `roles/*.md` — промпты из `backend/swarmdeck/agents/prompts` (source в `roles/manifest.json`); права на них не подтверждены как MIT. Это quarantine/reference: не выдавать за собственную разработку, не публиковать, не копировать в `roles/local`; перед публикацией — отдельная проверка.
- `roles/rooms/self-dev/*` — отдельный flow, права не подтверждены; не копировать в `roles/local`.
- deepseek-harness — MIT с notice; hoplite — лицензии нет (`private:true`), только clean-room паттерны, не код/схемы.
- `harness-app/src-tauri/Cargo.toml` — license не указан; добавить.
- Перед копированием любого reverse-кода — clean-room запись: источник, лицензия, что именно взято, кто проверил, дата.

## 15. Риски

- Локальный `run` не поддерживает steer — нужен sidecar/SteerTransport.
- 38 ролей не подключены; `roles/local/*.md` ещё нет; registry не во всех call sites.
- `max_turns` не маппится в `Limits.steps`; `background` — очередь до `wait_children`, не параллельный запуск.
- `task.run` серверный; не использовать для локального v0.0.2.
- Модель/провайдер: без ключа sidecar не стартует; fake-режим для тестов.
- Snapshot секретов: исключения + redaction; не обещать «не читается»; `LocalPort.write` не блокирует `.env`.
- Роли могут шуметь: eval на known-bug, ограничение количества.
- `write` пока не atomic; включать живые правки только после `atomic-write` и закрытия B1–B7.
- `never`/unknown обходят hard floor; `run` без `--mode` идёт в `never` — не выставлять из UI, требовать explicit mode.
- `stop` не убивает child и не даёт `aborted` — итог может быть нечестным.
- Cycle token не вызывается в run/resume — возможны два цикла и потеря итога.
- Checkpoint v3 ломает текущий тест v3 — обновить явно.
- Tauri host использует общий контракт, но parity/close/license/валидатор не проверены (B7).
- Лицензии/права серверных ролей и отсутствие LICENSE — release blocker.
