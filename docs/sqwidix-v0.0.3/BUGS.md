# Sqwidix v0.0.3 — Каталог реальных багов и рассинхронов (`BUG-01` .. `BUG-31`)

Все пункты ниже подтверждены прямым чтением кода, полным прогоном тестов и ревью двух независимых аудиторов на ветке `ui/harness-studio-redesign`.

---

## P0 — Блокеры сквозного запуска (Cross-Boundary & Core Broken)

### `BUG-01` — Несовместимая схема `manifest.json`, resolution enum и место хранения `WriteJournal`
- **Где:**
  - `harness/src/harness/snapshot.py:240-253` vs `harness-app/src/main/cycle/supervisor.ts:688-754`
  - `harness/src/harness/rollback.py:15, 141` vs `harness-app/src/shared/contract-rules.json:32`, `contract.ts:254`, `src-tauri/src/contract.rs:383`, `supervisor.ts:302, 677`
  - `harness/src/harness/loop.py:302, 984-1002`, `harness/src/harness/sidecar.py:477`, `harness/src/harness/cycle.py:143-145`
- **Суть (3 рассинхрона):**
  1. `snapshot.py` сериализует `SnapshotManifest.files` как JSON-массив, а `supervisor.ts` и `tests/bridge.test.ts:287` читают `manifest.files` как dict (`Object.entries(array)` даёт `"0","1","2"`).
  2. Enum выбора при конфликте: Python `rollback.py:15, 141` принимает `"restore" | "keep_current"`, а TS/Rust контракт и UI — `"revert_agent" | "keep_current"`.
  3. 3-way `rollback.py:51-103` требует `WriteReceipt` (`expected_result_sha256`) из `WriteJournal`, но `loop.py:302` пишет журнал в `shared.session.dir`, `sidecar.py:477` меняет `session_id` на `<sid>-exec` при `plan_before_edit`, а при `read_only` `cycle_dir` лежит в `state_dir/cycles/...`, не в `.harness/cycles/...`.
- **Как чинить:** Сделать Python (`harness cycle diff|rollback --json`) единственным источником правды для 3-way diff/rollback, сохранять `WriteJournal` в каталоге цикла (включая exec-фазу), поддерживать маппинг `"revert_agent" ↔ "restore"` и делегировать `supervisor.ts` к Python CLI (при сохранении совместимости чтения в `tests/bridge.test.ts:287`).

### `BUG-02` — `CycleProvider` не подписан на `client.onEvent(...)` и крутит `FakeCycleTransport` в `real` mode
- **Где:** `harness-app/src/renderer/cycle/store.tsx:156, 222-408`.
- **Суть:** Единственный источник `runs` — `fakeTransport.subscribe(...)`. Все экшены (`confirmStart`, `approvePlan`, `answerQuestion`, `resolvePermission`, `steerCycle`, `triageFinding`, `updateLimits`, `stopCycle`, `stopAllCycles`) при `engineMode === "real"` шлют RPC и тут же мутируют UI через `fakeTransport.*(...)`.
- **Как чинить:** Выделить чистый reducer `BridgeEvent`, подписаться на `client.onEvent(...)` при `engineMode === "real"`, гидрироваться через `cycle.status` **только** при `engineMode === "real"` (не ломая `tests/ui/studio-settings.test.tsx:225-250`, где в дефолтном fake mode допускаются только `["app.info", "folder.list"]`) и убрать вызовы `fakeTransport.*` в real-ветке.

### `BUG-03` — Поломанный lifecycle стрима `cycle.start` в Electron `bridge.ts` (`state: "ended"` сразу и `stopAll`)
- **Где:** `harness-app/src/renderer/cycle/store.tsx:246-260`, `harness-app/src/main/bridge.ts:487-531`.
- **Суть:** `startStream("cycle.start")` резолвит `this.run("cycle.start")` сразу после ответа sidecar на handshake `start` — тут же эмитит `state: "ended"` и удаляет `streamId`. А отмена стрима в `bridge.ts:489-491` вызывает `supervisor.stopAll("stream_stop")`, убивая циклы **во всех папках**.
- **Важно (`НЕ ЛОМАТЬ`):** Оставить `cycle.start` как `kind: "stream"` в `bridge-contract.json` (перевод в `invoke` сломает `bridge-cases.json`, `bridge-parity.test.ts`, `supervisor.test.ts`, `test_desktop_bridge_protocol.py` и `src-tauri/tests/parity.rs`). Удерживать `streamId` подписанным на `supervisor.subscribeFollow(...)` до терминального события этого `cycleId`, а при `stream.stop` вызывать точечный `cycle.stop` только для этого `(folderId, cycleId)`.

### `BUG-04` — Sidecar отвергает `findings.triage` ошибкой `unsupported`
- **Где:** `harness/src/harness/sidecar.py:613-633` vs `harness/src/harness/cycle_protocol.py:15, 98, 229` и `supervisor.ts:496-504`.
- **Суть:** В `sidecar.py:handle_command` отсутствует ветка `elif cmd == "findings.triage":`, из-за чего запрос уходит в `unsupported`.

### `BUG-05` — Три точки чтения `default_registry()`, каталог `roles.save`, DoS одним битым `.md` и non-editable путь
- **Где:** `supervisor.ts:856-872` vs `subagent_registry.py:23, 307-335`, `sidecar.py:405, 653`, `loop.py:1086, 1131`.
- **Суть (4 дефекта сразу):**
  1. `supervisor.ts:saveRole` пишет в `<workspace>/.harness/roles/<role>.md`, а `default_registry()` грузит только глобальный `roles/local/`.
  2. `default_registry()` вызывается в **3 местах**: `sidecar.py:653`, `sidecar.py:405` и `loop.py:1086, 1131` (поскольку `sidecar.py` не передаёт `Deps.registry`).
  3. `supervisor.ts:856` пишет невалидированный markdown; при этом в `subagent_registry.py:328-334` один битый `.md` бросает `RoleValidationError` и роняет загрузку **всех** ролей воркспейса (DoS).
  4. `subagent_registry.py:23` вычисляет `parents[3] / "roles" / "local"`, что работает только в source checkout, но ломается в wheel/non-editable установке.
- **Как чинить:** Валидировать frontmatter до записи в `roles.save`, изолировать повреждённые workspace-роли вместо падения всего каталога и передавать `extra_dirs=(ws/.harness/roles,)` во все 3 точки.

### `BUG-06` — В `intake.py` метод `Question.from_dict` оказался мёртвым кодом внутри `assess_prompt_completeness` (`6` падений `pytest`)
- **Где:** `harness/src/harness/intake.py:63-102` (уточнённый диагноз, падают `tests/test_intake.py` 6/6).
- **Суть:** `assess_prompt_completeness()` (`intake.py:68-90`) была вставлена по отступам между `Question.to_dict` (`63-65`) и `Question.from_dict` (`92-101`). В итоге `Question.from_dict` уже существует, но застряла как недостижимый локальный `def` внутри `assess_prompt_completeness`! `FeatureIdea.from_dict` (`120-128`) и `Decision.from_dict` (`140-145`) целы.
- **Как чинить:** Вынести `assess_prompt_completeness` из класса `Question` ниже `Question.from_dict`, восстановив нормальный отступ метода (без дублирования реализации).

### `BUG-20` — В `bridge-contract.json` не описаны правила для `planBeforeEdit`, `resume`, `reason` → краш `invalid_contract` в real mode
- **Где:** `harness-app/src/shared/bridge-contract.json:4-103` (`params` map) vs `optionalParams` (`:1008`, `:1036-1037`, `:1074`, `:1173`, `:1185`); `contract.ts:280-284, 311-315`; `src-tauri/src/contract.rs:237-244`; `store.tsx:241, 254, 391, 402, 404`.
- **Суть:** `store.tsx` в real mode всегда передаёт `planBeforeEdit` (`cycle.grant` / `cycle.start`) и `reason` (`cycle.stop` / `cycle.stopAll`), а `checkParam` в TS и Rust бросает `invalid_contract` (`contract has no rule for parameter ...`), потому что этих ключей нет в top-level `"params"` карты `bridge-contract.json`.
- **Как чинить:** Добавить `"planBeforeEdit": "bool"`, `"resume": "bool"`, `"reason": "text:200"` в `"params"` + добавить тест полноты схемы в `tests/contract.test.ts` и `harness/tests/test_desktop_bridge_protocol.py`.

### `BUG-21` — `LocalFolderBridge.configFor()` не пишет `[model]`, а `desktop.toml` никогда не создаётся
- **Где:** `harness-app/src/main/bridge.ts:135-147, 221`, `harness-app/src/main/store.ts:13-18`, `harness/src/harness/config.py:27-29`.
- **Суть:**
  1. `configFor()` перезаписывает `<sessionDir>/folders/<id>.toml` только секциями `[workspace]`, `[session]`, `[owner]`. Секция `[model]` отсутствует, поэтому `sidecar.py` всегда берёт зашитый дефолт `http://127.0.0.1:12040/v1` и `key_file=None` — в Electron вообще нет способа передать провайдера или `https://api.zakapi.tech/v1`.
  2. Папочно-независимые операции (`doctor` и др.) передают `--config <sessionDir>/desktop.toml` (`bridge.ts:221`), но этот файл никто не создаёт (`ConfigError: нет файла конфигурации`).
  3. Отсутствует persistence профиля модели в main-процессе / `ShellStore`, нативный picker `0600` файла ключа и host RPC настройки модели.

### `BUG-22` — Конфликт схемы и блокировки на `active-cycles.json` / `active-cycles.lock` (фриз Electron на 2 секунды)
- **Где:** `harness/src/harness/cycle.py:353-396` (`GlobalCycleRegistry`) vs `harness-app/src/main/cycle/registry.ts:20-123` (`ActiveCyclesRegistry`).
- **Суть:** Оба компонента лезут в одни и те же два файла с несовместимой логикой:
  - Python пишет JSON-словарь `{"v": 1, "cycles": {...}}`, Electron — JSON-массив `{"version": 1, "cycles": [...]}`; оба перезаписывают чужой файл как невалидный.
  - Python использует `fcntl.flock` и не удаляет `active-cycles.lock`; Electron крутит **синхронный busy-wait на `2000ms`** через `openSync(..., "wx")` (`registry.ts:41-65`) и удаляет файл лока (`unlinkSync`), что фризит event loop Electron main и ломает `flock`-иноду.
- **Как чинить:** До включения `GlobalCycleRegistry` в `sidecar.py` (`V3-P1-07`) унифицировать формат JSON и неблокирующий/совместимый механизм блокировки (или разделить host-реестр и sidecar-реестр с единым read-merge).

### `BUG-23` — Кнопка `Steer plan` в `PlanCard.tsx` вызывает `steerCycle` вместо `approvePlan(..., "revise")` и вешает sidecar
- **Где:** `harness-app/src/renderer/cycle/components/PlanCard.tsx:51-56` vs `harness/src/harness/sidecar.py:444-468, 915-921`.
- **Суть:** В режиме `waiting_plan` sidecar выходит из ожидания **только** по `self._plan_decision in ("approve", "revise")` из `_handle_plan_approve`. Вызов `steer` оставляет sidecar в `waiting_plan` навсегда. При исправлении на `approvePlan(..., "revise", ...)` нужно сохранить поведение `FakeCycleTransport.approvePlan` под `tests/ui/cycle-plan-before-edit.test.tsx:61-62`.

### `BUG-24` — Отсутствующие события протокола (`question.answered`, `plan.approved`, `findings`) заклинивают `CycleSupervisor` и блокируют триаж
- **Где:** `harness/src/harness/sidecar.py:875-921`, `cycle_protocol.py:49-83, 233-235`, `harness-app/src/main/cycle/{protocol.ts:97-138,222-286, supervisor.ts:204-208,439-441, normalizer.ts:175}`.
- **Суть (3 разрыва):**
  1. `_handle_answer` (`sidecar.py:875-903`) не эмитит `question.answered`, а `supervisor.ts:206` и `protocol.ts:232` выходят из `waiting_user` и очищают `pendingQuestions` только по `question.answered`.
  2. `_handle_plan_approve` (`sidecar.py:915-921`) не эмитит событие выхода из `waiting_plan`, а `protocol.ts` не сбрасывает `waiting_plan` на `step` — поэтому `normalizer.ts:175` запрещает `findings.triage(action="fix")`.
  3. Ни `cycle_protocol.py`, ни `protocol.ts` не содержат события `findings` или поля `findings` в `stage.finished`/`finished`, а `cycle_protocol.py:233-235` + `supervisor.ts:439-441` блокируют команды в терминальном состоянии → нужна pre-terminal стадия ревью/триажа (или разрешение post-review триажа) синхронно в Python, TS и `tests/fixtures/protocol/`.

### `BUG-25` — Поломанный runtime `plan_before_edit` и двойная регистрация `ask_user` в `sidecar.py` / `loop.py`
- **Где:** `harness/src/harness/sidecar.py:428-478, 570-585, 678, 813-853`, `harness/src/harness/loop.py:928-942`.
- **Суть (4 дефекта):**
  1. При второй ревизии плана (`:456`) захардкожен `f"{self.session_id}-plan2"` (коллизия ID).
  2. Exec-фаза (`:477`) запускается с `exec_sid = f"{self.session_id}-exec"` без обновления `self.session_id`/`self.session_dir` → `_record_clean_close()` (`:574`) помечает checkpoint план-сессии вместо exec, а `AgentLoop._question_store` расходится по пути с `sidecar._question_store`.
  3. Plan-фаза запускается с сырой задачей без read-only инструкции планирования и всегда эмитит пустые `files_planned: [], risks: []`.
  4. `loop.py:928-941` вызывает `question_store.ask(...)`, а следом `sidecar.py:818-831` повторно вызывает `question_store.ask(..., question_id=qid)` и глушит ошибку дубликата; таймаут вопросов владельца ошибочно взят из `permission_timeout_s` (`120s`).

### `BUG-26` — `NetworkGate` не подключён ни в `sidecar.py`, ни в `cli.py`
- **Где:** `harness/src/harness/sidecar.py:390-425` (`web=None, browser=None` даже при `network == "gate"`), `harness/src/harness/cli.py:500-501` (`UrllibWebClient`/`LazyBrowser` создаются с `gate=None`).

### `BUG-27` — `HttpModel.check()` возвращает `True` при HTTP 401/403/404, а `read_secret_file()` молча игнорирует голый ключ без `=`
- **Где:** `harness/src/harness/model.py:128-138`, `harness/src/harness/config.py:338-344`.
- **Суть:** `HttpModel.check()` считает любой `exc.code < 500 and exc.code != 429` успехом (то есть невалидный/отсутствующий ключ → HTTP 401 проходит проверку!). А `read_secret_file()` пропускает строки без `"="` (`if ... "=" not in line: continue`), из-за чего файл с одним ключом без `HARNESS_API_KEY=` даёт пустой ключ `_key = ""`.

---

## P1 — Критичные баги ядра, моста, UI и тестовой инфраструктуры

### `BUG-07` — Регрессии `breakage_report.py` + B1 floor в `loop.py` (`6` падений `pytest`)
- **Где:** `harness/src/harness/breakage_report.py:220-252`, `harness/src/harness/loop.py:946-953`.
- **Уточнённые 2 причины (важно не сломать `test_cli_diagnostics_p1_5.py:64-66`):**
  1. `test_breakage_watchdog.py:35` (`[none-dangerous]`, `[exception-dangerous]`): `loop.py:951` (`B1` hard safety floor `guard_reason`) режет `../outside.txt` **раньше**, чем `gate.evaluate` доходит до JEV, поэтому `jev_unavailable` не срабатывает.
  2. Остальные 4 теста (`test_breakage_report.py`, `test_breakage_root_fatal.py`, `test_breakage_watchdog.py:72`): **нельзя** возвращать `delivered=True` из `notify_delivery()` при `self._publish is None` (это сломает `test_cli_diagnostics_p1_5.py:64-66` и `doctor --notify-test`). Нужно корректно обрабатывать `self._publish is None` в `_deliver()` (`breakage_report.py:236-238`), чтобы journal-only репортёр не накручивал `delivery_failures`.

### `BUG-08` — `sidecar.py` обходит `ResilientModel` / `CircuitBreaker` + ловушка двойного `usage`
- **Где:** `harness/src/harness/sidecar.py:40, 306-310, 394`, `harness/src/harness/model.py:336-342, 377-383`.
- **Суть:** `sidecar.py:394` инстанцирует голый `HttpModel`. При подключении `ResilientModel` важно **отфильтровать `"usage"`** из проксирования `ResilientModel.on_event`, иначе `_SidecarModelProxy._after_model_call` (`sidecar.py:306-310`) и `ResilientModel.complete` проэмитят `"usage"` дважды на каждый вызов.

### `BUG-09` — Регрессии `project_intake.py` (`:`) и `chat` REPL (`5` падений `pytest`)
- **Где:** `harness/src/harness/project_intake.py:65`, `harness/src/harness/tui/chat_repl.py:239, 289-291`, `harness/tests/conftest.py:133`, `test_chat_repl_local_regressions.py:21, 261`, `test_cli_full.py:304`.
- **Уточнённые 3 причины:**
  1. `project_intake.py:65`: `word.strip("`'\".,;()")` не включает `":"` → `"бюджет:"` триггерит проверку NTFS ADS `:` в `secret_paths.py:45, 75-76` и даёт `requires_confirmation('smart') == True`.
  2. `test_chat_repl_local_regressions.py:21` & `test_cli_full.py:304`: падает `input_fn` (не `FakeModel`), потому что `run_chat_repl` по умолчанию ставит `approval_mode="careful"` (`chat_repl.py:239`) и запускает 10-вопросный `intake_turn`. При починке **нельзя сломать** `test_intake_cli.py:102-148`, который как раз требует `intake_turn` в `careful` REPL!
  3. `test_chat_repl_local_regressions.py:261` (`'ultra' == 'never'`): после изменения `make_deps` в `conftest.py:133` дефолтный `approval_mode` стал `"ultra"`, и тест держит устаревшую проверку `'never'`.

### `BUG-10` — `supervisor.ts` rollback/diff неполный (новые файлы, `mkdirSync`, 3-way)
- **Где:** `harness-app/src/main/cycle/supervisor.ts:673-758`. (Закрывается делегированием к Python CLI в `BUG-01` / `V3-P1-01`).

### `BUG-11` — Backpressure в `supervisor.ts` выбрасывает события `step` вопреки `PROTOCOL.md §1`
- **Где:** `harness-app/src/main/cycle/supervisor.ts:173-175`. (Строка `174` удаляет `step` при переполнении очереди вместо «ONLY heartbeat»).

### `BUG-12` — Dev-поиск CLI, слепой `stderr` и запрет `N4` на `stderrTail`
- **Где:** `harness-app/src/main/index.ts:32-43`, `harness-app/src/main/cycle/sidecar-process.ts:69-70`.
- **Важно (`N4`):** Кольцевой redacted-буфер `stderr` в `SidecarProcess` держать **строго приватным** в main / `diagnostics.bundle` — **никогда** не добавлять `stderrTail`/`stderr_tail` в `InvokeResult`, `BridgeEvent`, `AppInfo` или Rust IPC (проверяется `tests/ipc-contract.test.ts:63,79`, `stream-stop.test.ts:102`, `electron-tauri-parity.test.ts:45,48`, `test_desktop_bridge_protocol.py:513`).

### `BUG-13` — `mcp.testConnection` проверяет только URL/SSRF без реального MCP probe
- **Где:** `harness-app/src/main/cycle/supervisor.ts:874-904`.

### `BUG-15` — `9` host RPC из Electron main имеют `0` вызовов в `harness-app/src/renderer/`
- **Список:** `cycle.diff`, `cycle.rollbackPreview`, `cycle.rollback`, `cycle.export`, `diagnostics.bundle`, `roles.save`, `commands.list`, `commands.preview`, `mcp.testConnection`.

### `BUG-16` — `6` разделов `Settings` на захардкоженных константах (`!native` fallback в тестах!)
- **Где:** `SkillsSection.tsx:11`, `HooksSection.tsx:28`, `McpSection.tsx:11`, `CommandsSection.tsx:10`, `SubagentsSection.tsx:13`, `DataMemorySection.tsx:13`.
- **Важно:** `tests/ui/settings-{skills,hooks,mcp,data-memory}.test.tsx`, `slash-commands.test.tsx`, `cycle-subagents.test.tsx` рендерят секции без desktop-моста (`native=false`) — при отсутствии host RPC нужно сохранять локальный demo-fallback или обновить тесты.

### `BUG-19` — Полная инвентаризация оставшихся `17` не-баговых падений `pytest` (+ 4 исключённых файла)
- **11 CLI-тестов без `--mode careful|ultra` (`V3-D2`):** `test_cli_project.py` (`7`), `test_budget_pre_http.py` (`2`), `test_cli_diagnostics_p1_5.py` (`1`), `test_cli_full.py:85` (`1`).
- **4 устаревших контракта:** `test_progress_heartbeat.py:66`, `test_skills.py:105` (`skill_view`), `test_memory_integration.py:65` (`<hidden_prompt>`), `test_config_cli.py:59` (удалённый `КОНТРАКТ-ПОВЕДЕНИЯ.md`).
- **2 + 4 серверных теста (`fastapi`, `pydantic`, `sqlalchemy`):** `test_hparity_e2e_acceptance.py` (`2`) + `test_{offline_worker,persistent_worker,server_worker_lifecycle,port_surface}.py` (`4`).

### `BUG-28` — Гонка shutdown Electron ↔ sidecar, краш уничтоженного `webContents` и пустой `unlockPrompt`
- **Где:** `harness-app/src/main/index.ts:111-143, 168-175`, `bridge.ts:414-428`, `supervisor.ts:622-641`, `sidecar.py:957-1002`.
- **Суть:**
  1. `index.ts:141`: `mainWindow?.webContents.send(...)` не проверяет `!mainWindow.isDestroyed() && !mainWindow.webContents.isDestroyed()` → при закрытии окна `bridge.ts:427` падает на `Object has been destroyed`.
  2. `sidecar.py:957-964` отвечает `ok` на `shutdown` до `self._worker.join(timeout=5.0)` (`:1001`), а `supervisor.ts:629` ждёт только RPC reply (не `close` процесса), и `index.ts:173` вызывает `app.exit(0)` до завершения `_record_clean_close()` и `SessionEnd` hooks; плюс `bridge.ts:419-420` параллельно вызывает `stopAll("stream_stop")` и `supervisor.shutdown()`.
  3. `index.ts:111-143` не передаёт `unlockPrompt` в `LocalFolderBridge` (`auth.requestUnlock` всегда падает).

### `BUG-29` — Разрывы Renderer UX на живом цикле (folderId `"local-studio"`, `RpcError`, `network`, `limitsJson`, Resume, Composer)
- **Где:** `CyclePanel.tsx:30`, `StartCard.tsx`, `PlanCard.tsx`, `QuestionCard.tsx`, `PermissionCard.tsx`, `StatusCard.tsx`, `store.tsx:246-260, 410-453`, `studio.tsx:20, 128-143`, `ConversationPane.tsx:156`, `Composer.tsx:28-49`, `FollowupBanner.tsx`.
- **Суть:** `CyclePanel` подставляет дефолт `"local-studio"` (ломается об UUID-валидацию `ipc.ts:212`); карточки не показывают `RpcError`; `StartCard` не даёт выбрать `network` (`denied`/`gate`); `store.tsx` не шлёт `limitsJson`; `studio.tsx` создаёт два разных `DesktopClient` и не отдаёт его через `useStudio()`; `ConversationPane` захардкожен на `Offline · local simulation`; `Composer` не шлёт `steer` активному real-циклу; `FollowupBanner` не запускает следующий queued task; `StatusCard` не имеет кнопки `Resume`.

### `BUG-30` — Тонкие баги прав и таймаутов в `sidecar.py`
- **Где:** `harness/src/harness/sidecar.py:322, 418`.
- **Суть:** Строка `322` ставит `permission.request.expires_at = utc_now_iso()` (истекает в момент создания вместо `now + permission_timeout_s`). Строка `418` передаёт `confirm=self._confirm_handler` только для `permission_mode == "ask"`, из-за чего в `full` (`ultra`) опасные/секретные операции, требующие confirm в `loop.py:949-952`, молча отклоняются без `permission.request`.

### `BUG-31` — Дыры в инфраструктуре сборки и E2E (`vite.config.ts`, `verify-build.mjs`, `playwright.config.ts`, `live_eval`)
- **Где:** `harness-app/vite.config.ts:6`, `scripts/verify-build.mjs`, `harness-app/playwright.config.ts:14, 24, 36-41`, `harness/tests/test_roles_eval_benchmark.py:66-69`.
- **Суть:**
  1. `vite.config.ts:6` не externalizes `node:net`, `node:url`, `node:http`, `node:https`, `node:dns`, `node:tls` (мешает MCP/model probe в Electron main).
  2. `scripts/verify-build.mjs` не проваливает сборку при предупреждении Vite `>500 kB`.
  3. `playwright.config.ts` использует `testDir: "./e2e"` (не `tests/e2e/`) и запускает только Chromium против `vite preview` — нужен отдельный `_electron.launch` раннер (`test:e2e:electron`) для реального Electron + `sidecar.py`.
  4. `tests/test_roles_eval_benchmark.py:66-69` — пустая заглушка `@pytest.mark.skip` (`pass`) без реальной eval-проверки.

---

## P2 — UX / Производительность / Вторая фаза (Tauri)

### `BUG-14` — `supervisor.ts:exportCycle` отдаёт 4-строчную заглушку вместо полного отчёта `cycle_export.py`
- **Где:** `harness-app/src/main/cycle/supervisor.ts:760-785`.

### `BUG-17` — Заглушка отката в `RewindTimeline.tsx` + размер главного чанка >500 kB
- **Где:** `harness-app/src/renderer/cycle/components/RewindTimeline.tsx:1-49`, `dist/renderer/assets/index-*.js` (`497 KiB` / ~`508 kB` decimal).
- **Важно для lazy-splitting:** `tests/ui/studio-settings.test.tsx:136-147` кликает все 10 вкладок `Settings` синхронно → лениво подгружать `SettingsView` целиком одним чанком (плюс `StudioDiffViewer` / `RewindTimeline`), но **не** отдельные внутренние вкладки.

### `BUG-18` — Tauri Rust `transport: "host"` заглушка + сломанный toolchain *(Phase 4 по `V3-D1`)*
- **Где:** `harness-app/src-tauri/src/bridge.rs:447-456` + битые симлинки `~/.local/bin/{cargo,rustc}`.
