# Sqwidix v0.1.0 — подтверждённые дефекты и техдолг на входе

## 1. Баги харнесса (`harness/src/harness/`), выявленные в `v0.0.9` и аудите

1. **`skills_progressive.py:63` (`NameError`):** вызывает `LOGGER.debug(...)`, но `LOGGER` не определён в модуле — падение при наличии двух корней с одинаковым именем скилла.
2. **`tools.py:328-388` & `actions.py:25-47` (`search_files` vs content search):** `search_files` проверяет только имена файлов (`fnmatch.fnmatch`), `code_search` отсутствует в `ACTIONS` и не индексирует `.svg`/`.html`. В `CAN-01` поиск `</svg>` возвращал «ничего не найдено».
3. **`tools.py:264-266` (`read` offset/limit):** режет по символам, а не по строкам (ломает теги длинного однострочного/многострочного SVG/HTML); отсутствует раздельный ключ byte-vs-line в `ReadTracker`.
4. **`loop.py:110-115` (`parse_action`):** отклоняет `{"action": "finish", "summary": ..., "report": ...}` (без `"params": {...}`), что вызвало `protocol_error` на шаге 13 в `bench-mini`.
5. **`config.py:28` & `model.py:81`:** устаревший дефолт `deepseek-v4.1-flash-1017`; `HttpModel.__init__` жёстко требует legacy-ключ `HARNESS_*` (игнорируя `SQWIDIX_API_KEY`).
6. **`cli.py:536,566` (`project_only = True`):** задание `fallback_model` или `mini_model` молча урезает `allowed_tools` и переводит `network_mode="denied"`.
7. **`hooks.py:1,49-53,95-111,173-174`:** нецензурный публичный идентификатор `zaebal_user_prompt_hook` / `[Z.A.E.B.A.L SELF-AUDIT TRIGGERED]`; `.harness/hooks.json` парсится только для UI (`desktop_workspace.py:154-160`) и не регистрируется в `HookEngine`.
8. **`mcp_stdio.py:259-261` & `mcp.py:94-122`:** `tools/call` зашивает `"arguments": {}`; `clean_mcp_env`, `network_mode`, `network_gate` не используются.
9. **`skills_marketplace.py:24,96,126` & `surfaces.py:18,78-96`:** старый URL `drakezakuru/harness`, `~/.cache/harness/skills`, `PRODUCT = "harness"`; `skills_kb.py` не используется в рантайме.
10. **`tui/__init__.py:27,32`:** `ALLOWED_PRESETS` импортируется из `check_catalog` и тут же перезаписывается.

## 2. Баги сценариев (`REPO-01`, `REPO-04`, `REPO-06`)

1. **`backend/swarmdeck/runtime/code_action.py:136-139` (`REPO-04`):** `execute_code` безусловно добавляет `unshare --net`, падая с `EPERM` на хостах с AppArmor userns до запуска Python (`edit_done`, `network_off`, `timeout_enforced`, `memory_enforced` = `false`); при `network_namespace=False` ложно заявляет `network_disabled=True` (`170`).
2. **`harness/src/harness/live_provider.py:10-11` & `test_roles_eval_benchmark.py:101-133` (`REPO-06`):** жёстко прибита снятая модель `free/deepseek/deepseek-v4.1-flash-1017:free`, зашит legacy-ключ (`119`) и смешаны `HARNESS_*`/`SQWIDIX_LIVE_CONFIG` (`110,124`).
3. **`checks/real_scenario.py:19-26,59` (`REPO-01`):** требует удалённый пакет `hermesrooms` и `rooms/implementer/SPEC.md`.

## 3. Баги `backend/swarmdeck/services/`

1. **`harness_runtime.py:177,214-219`:** необработанный `KeyError`/`ValueError` при отсутствии `prompt_bundle_id`; строковая классификация `BindingError`.
2. **`harness_control.py:65,82,146-154,171-179,203-204`:** отсутствие проверки `run is None`; `_Bridge._call` не ловит `TimeoutError`/`CancelledError`/`RuntimeError`; `SteerBridge.applied` падает на пустых `override_ids`; `EventBridge.emit` молча глотает ошибки.
3. **`harness_autopilot_status.py:4,35-41`:** ссылка на несуществующий `deploy/harness-autopilot-status`; не различает missing vs corrupt JSON; отрицательный `age` при clock skew.

## 4. Расхождения Desktop (`harness-app/`)

1. **`SQWIDIX_API_KEY` не принимается в Desktop:** `bridge.ts:93,101`, `model-credentials.ts:75`, `store.rs:117,124,162`, `sidecar-process.ts:162` зашиты на legacy `HARNESS_*`. Key files.
2. **`fallbackKeyFile`:** `modelSummary` (`bridge.ts:237`, `bridge.rs:1426`) отдаёт сырой путь в рендерер; однослотовый `model.pickKey` не поддерживает выбор второго ключа.
3. **`model.test`:** игнорирует тело `/models` (`bridge.ts:339`, `bridge.rs:443-445`), не проверяя наличие `Model ID`.
4. **`StatusCard.tsx`:** `.cy-*` классы отсутствуют в CSS (`harness-app/src/renderer/styles/`), часть строк не переведена на русский (`passed`, `activeCycle.state`, `estimated`, `Not tracked`, `cache hit: n/a`), нет `aria-controls` и `role="list"`.
5. **E2E (`e2e-tauri/cycle-real-sidecar.mjs`, `e2e-electron/cycle-real-sidecar.spec.ts`):** в Tauri нет `401/503/429`; ни в одном E2E нет `provider.fallback` и `child.started`/`child.finished` в UI.

## 5. Устаревшие файлы в `deploy/` и `controller/` + legacy-инвентарь

- `controller/autopilot.py` (915 строк) дублирует `deploy/harness-autopilot/controller.py` (1119 строк).
- Неприменённые/устаревшие `.patch`: `deploy/harness-autopilot/controller.patch`, `deploy/game-autopilot/integration.patch`.
- Kokoleka-артефакты в `deploy/`: `deploy/crewai/`, `deploy/game-autopilot/`, `deploy/harness-autopilot/quarantine.json`.
- `scripts/rename-baseline.json`: `475` файлов, `1920` вхождений (из них `289` в `docs/`, `111` в `harness/`).
