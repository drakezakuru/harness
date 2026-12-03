# Sqwidix v0.0.2 — SECURITY READINESS (B1–B7)

**Статус аудита:** 2026-11-30. Только чтение документации и кода. Код не менялся, тесты **NOT RUN**, сеть и секреты не использовались, live writes не выполнялись.
**Предмет:** подтвердить или опровергнуть блокеры B1–B7 из `../SECURITY-BLOCKERS.md`, дать точный fix, тест, зависимость, остаточный риск и gate; добавить найденные новые gaps.
**Дизайн-fix:** `SECURITY-FIX-DESIGN.md` — точные файлы/функции/контракт, порядок, зависимости, тесты, gate, rollback и residual risk для B1–B7 и N1–N7. Статус плана — `CLOSED-BY-PLAN`; код — `OPEN`; `CLOSED` не присвоен ни одному пункту; live-write gate не открыт.
**Правило статусов:** `OPEN` — дыра в коде подтверждена; `CLOSED-BY-PLAN` — дыра в коде подтверждена, но план содержит полный fix + test + gate; это статус **планирования**, а не реализации. `CLOSED` не присвоен ни одному пункту. `CLOSED-BY-PLAN` **не открывает** live-write gate.

## 0. Итог

| ID | Проверка | Код | План | Live-write gate |
|---|---|---|---|---|
| B1 | Approval fail-open (`never`/unknown обходят hard floor) | **OPEN** | `CLOSED-BY-PLAN` | закрыт |
| B2 | `LocalPort.write` не защищает секреты; нет atomic write | **OPEN** | `CLOSED-BY-PLAN` (дизайн §3.B2, N1/N2) | закрыт |
| B3 | Grant проверяется только при `folderId` | **OPEN** | `CLOSED-BY-PLAN` | закрыт |
| B4 | Renderer получает CLI path/stderr и задаёт owner password | **OPEN** | `CLOSED-BY-PLAN` | закрыт |
| B5 | `stop` не убивает child и не даёт честный `aborted`/`effect` | **OPEN** | `CLOSED-BY-PLAN` (дизайн §3.B5; phase-2 минимум) | закрыт |
| B6 | `permissionMode` — локализованная строка, не enum | **OPEN** | `CLOSED-BY-PLAN` | закрыт |
| B7 | Tauri parity, license, close | **OPEN** (факт «нет общего контракта» опровергнут частично) | `CLOSED-BY-PLAN` (дизайн §3.B7; foundation) | закрыт |

**Вывод:** ни один из B1–B7 нельзя считать закрытым. Все семь подтверждены в коде (B7 — с поправкой: общий `bridge-contract.json` у Electron и Tauri уже один). Live writes в пользовательской папке запрещены; разрешены только fake-core, temp-workspace и read-only проверки. Точный fix и порядок — `SECURITY-FIX-DESIGN.md`; `CLOSED-BY-PLAN` в таблице — статус дизайна, не реализации и не gate.

---

## 1. B1 — Approval fail-open

**Дизайн-fix:** `SECURITY-FIX-DESIGN.md §3.B1`; статус плана `CLOSED-BY-PLAN`, код `OPEN`.

**Вердикт: подтверждён полностью.** `never` и неизвестный режим обходят жёсткий пол.

### Факты кода

- `harness/src/harness/safety.py:119-136` — `needs_confirmation()`: `if mode == "never": return None` (`:127-129`) стоит **до** проверки `guard`; последняя строка возвращает `None` для любого неизвестного режима (`:136`).
- `safety.py:114-116` — `guard_reason()` (жёсткий пол) определён, но **не вызывается нигде** (единственное вхождение — определение). Жёсткий пол не является отдельным барьером.
- `safety.py:16` — `never` входит в `APPROVAL_MODES`; `safety.py:23` — подсказка модели «действуй без подтверждений».
- `harness/src/harness/loop.py:163` — `Shared.approval_mode: str = "never"`; `loop.py:801` — `Deps.approval_mode: str = "never"`; `loop.py:837` передаёт значение в `Shared`.
- `loop.py:722-743` — `danger`/`secret` вычисляются, затем `ask = needs_confirmation(...)`; при `never` `ask is None`, действие исполняется. `guard_reason` не используется. Кроме того, `PreToolUse` стоит **после** `danger_reason`/`secret_reason`, `confirm` и `JevGate`, а `pre_res.updated_input` (`:740-741`) подменяет `action` без `actions.validate()` и без повторной проверки hard floor/`confirm`/JEV.
- `harness/src/harness/hooks.py:170-180` — command-хук при `OSError`/`SubprocessError` (timeout) возвращает `allow=True` (fail-open) и наследует полный `os.environ` (с `HARNESS_OWNER_PASSWORD`).
- `loop.py:693` — `_execute()` не содержит повторной проверки hard floor и не проверяет `should_stop` перед вызовом инструмента.
- `harness/src/harness/cli.py:164-187,329,1858` — у `harness run` **нет** `--mode`, но не покрыты `--intake ultra` и `--auto-mode` (`:178-181`); `--mode` есть только у `chat` (`cli.py:187`), choices включают `never`; в `harness local run` (`cli.py:329,1858`) `--mode` занят boolean-флагом «показать режим и выйти»; `harness/src/harness/tui/chat_repl.py:484-488` — `/mode never` принимается.
- `cli.py:477-490` — `_default_deps()` не задаёт `approval_mode`/`confirm`; `harness/src/harness/offline_worker.py:257` — `Deps(model=...)` без режима; `harness/src/harness/server_runtime.py:370-373` — серверный runtime тоже без режима и без `confirm`.
- `harness/tests/test_approval_mode.py:52-57` — тест **закрепляет баг**: `test_never_and_default_do_not_ask` утверждает, что default = `never` и вопросов нет. Зелёный прогон этого теста не является доказательством безопасности.

### Точный fix

1. Убрать `never` из `APPROVAL_MODES`, UI и пользовательских конфигов; оставить только для тестового стенда с явным флагом `--unsafe-auto` и предупреждением. `chat --mode` choices: `ultra|careful|smart|always` без `never`.
2. `needs_confirmation`: сначала `guard = danger or secret`; `never` возвращает `guard`, а не `None`; неизвестный режим возвращает строку-причину (fail-closed → без `confirm` действие отклоняется).
3. Ввести обязательный engine-режим: `harness run --mode careful|ultra` (без default), развести `local run --show-mode` и `--mode careful|ultra`, покрыть `--intake`/`--auto-mode`; `server_runtime` требует явный режим или `allow_write=false`; `offline_worker` — явный.
4. Использовать `guard_reason()` как отдельный предварительный барьер во всех путях (`_execute`, server port, будущий sidecar), не полагаясь на `needs_confirmation`. Для `PreToolUse` либо запретить `updated_input`, либо после него обязательно прогонять `actions.validate() → allowlist → hard floor → confirm → JEV`; `hooks.py` сделать fail-closed (`allow=False, decision="deny"`) и передавать очищенный `env` + `start_new_session=True`.
5. Удалить/переписать `test_never_and_default_do_not_ask`; новый тест должен доказывать отказ, а не отсутствие вопросов.

### Тест

- `harness/tests/test_permissions_matrix.py::test_unknown_mode_fails_closed`
- `test_permissions_matrix.py::test_never_cannot_bypass_hard_floor`
- `test_permissions_matrix.py::test_run_requires_explicit_mode`
- `test_permissions_matrix.py::test_server_runtime_requires_explicit_mode`
- `test_permissions_matrix.py::test_pre_tool_use_revalidates_hard_floor`
- `test_permissions_matrix.py::test_hook_failure_fails_closed`
- Матрица `режим × действие × JEV × hook` (сейчас файла нет).

### Зависимость

B6 (enum `read_only/ask/full` и UI), B3/B4 (передача режима через bridge), `PROTOCOL.md` (mapping режимов). Fix B1 без B6 оставит локализованные строки в UI.

### Остаточный риск

Hard floor — эвристика (`danger_reason`/`secret_reason`), она не видит, например, запись в `.git/config` (см. N2). Prompt injection может предложить опасное действие; режим управляет только подтверждением, не намерением модели. `full`/`ultra` по-прежнему разрешает записи.

### Gate

Ни один mutating tool не выполняется без явного режима; `never`/unknown fail-closed; `guard_reason` вызывается всегда; тест, закрепляющий баг, удалён.

---

## 2. B2 — Запись секретов и atomic write

**Дизайн-fix:** `SECURITY-FIX-DESIGN.md §3.B2` (и `§4.N1`/`§4.N2`); статус плана `CLOSED-BY-PLAN`, код `OPEN`.

**Вердикт: подтверждён, но с двумя уточнениями.** (1) `patch._safe_workspace_path` действительно блокирует `.env/.session/.key/.pem/.p12`, однако его список **уже**, чем у `read`, и не совпадает с `safety.py`. (2) Серверный путь `dontdo.guards.harness_tools.WorkspaceTools` уже делает atomic write и защищает `.git`; B2 относится к локальному `LocalPort`/`patch`, а не ко всему продукту.

### Факты кода

- `harness/src/harness/tools.py:216-233` — `LocalPort.write()`: проверка workspace и protected-каталога сессии, затем `target.write_text(...)` + `chmod 0600`. Проверки `looks_like_secret_path`/`SECRET_NAMES` **нет**.
- `tools.py:170-189` — `read()` такую проверку делает, но список неполон: `id_ed25519`, `id_dsa`, `id_ecdsa`, `credentials.json`, `secrets.yaml`, `.htpasswd` не блокируются (сравните `safety.py:26-28` и `tools.py:28,180-189`).
- `harness/src/harness/patch.py:25-33` — `_safe_workspace_path()` блокирует `_SECRET_NAMES` (`patch.py:22`: `.env`, `.session`, `.key`, `harness.env`, `harness-notify.env`, `github_pat`), имена на `.env`, суффиксы `.pem/.key/.p12`; **не** блокирует `id_rsa`, `id_ed25519`, `.npmrc`, `.netrc`, `.git-credentials`, `credentials`, `secrets`, `.pfx`.
- `patch.py:57,115,157` — `apply_search_replace`, `apply_unified_diff`, manifest пишут `write_text` без atomic; `patch.py:115` создаёт каталоги.
- `patch.py:140-161` — `TurnCheckpointStore.save()` вызывает `_safe_workspace_path()` и при секретном пути **бросает исключение**, а не исключает файл с пометкой «неполный откат»; store не подключён к циклу — только `tui/chat_repl.py:417-421`.
- `dontdo/guards/harness_tools.py:25,45,183-224` — серверный порт: `_SECRET_NAMES` включает `.git`, `write()` делает temp + `O_EXCL` + `fsync` + `replace` + `fsync(dir)`; это подтверждает, что atomic-паттерн в проекте уже есть, но не в `LocalPort`.

### Точный fix

1. Один канонический модуль `harness/secret_paths.py`: компоненты `{.env,.npmrc,.netrc,.htpasswd,.git-credentials,credentials,secret,secrets,.git}`, префиксы `{.env.,id_rsa,id_ed25519,id_dsa,id_ecdsa}`, суффиксы `{.pem,.key,.p12,.pfx,.session}`; плюс имена `harness.env`, `harness-notify.env`, `github_pat`, `authorized_keys`, `known_hosts`, `credentials.json`, `secrets.yaml`. **Каноническая таблица, `NFKC`/запрет `:` (NTFS ADS) и read-allowlist — `../SECURITY-BLOCKERS.md §1 B2`.** Импортировать в `tools`, `safety`, `patch`, `dontdo`, Rust-хост (или генерировать константы из JSON).
2. В `LocalPort.write`/`read` и `snapshot` — пошаговое открытие от корня workspace через `dir_fd` (`O_NOFOLLOW | O_DIRECTORY`) с проверкой `st_nlink == 1` и `st_dev` (запрещено вызывать `.resolve()` до `lstat` и пропускать hardlink на `.env`); безусловный deny секретных путей (независимо от режима) и защищённых конфигов/VCS (см. N2).
3. Atomic write helper: пошаговый `dir_fd` + `O_NOFOLLOW`, temp в том же каталоге, `O_EXCL 0600`, запись, `fsync`, `rename`, `fsync(dir)`, base/result sha256; применить в `LocalPort.write`, `patch.apply_*`, manifest, undo.
4. Snapshot: исключать `.env`/ключи и **записывать** `excluded: [...]`, `complete: false`; не превращать исключение в отказ всего snapshot.
5. `patch._safe_workspace_path` не ослаблять; привести к каноническому списку.

### Тест

- `harness/tests/test_atomic_write.py::test_secret_path_write_denied`
- `test_atomic_write.py::test_patch_atomic_write`
- `test_atomic_write.py::test_env_not_in_snapshot`
- `test_secret_paths.py::test_secret_list_parity_py_ts_rs` (одинаковый список во всех слоях)
- `test_atomic_write.py::test_write_id_ed25519_denied`, `test_read_credentials_json_denied`
- Негативные: обход через `..`, symlink, hardlink, `.env.`/`.pfx`.

### Зависимость

Snapshot/atomic/rollback фазы 1 (`PLAN.md:85-92`), N1 (канонический список), B5 (атомарность и откат шага), `FUNCTIONAL.md §5`.

### Остаточный риск

Эвристика по имени не ловит секреты в файлах с произвольными именами и в содержимом; `chmod 0600` не защищает от чтения владельцем/рутом. `LocalPort` делает resolve-then-write — TOCTOU на symlink/hardlink возможен, пока не перейдём на `openat`/`O_NOFOLLOW` (серверный путь уже так делает). Секреты в stdout/stderr остаются (B4).

### Gate

Ни один tool не читает/пишет/патчит секретный путь; каждая live-запись atomic с хешами; snapshot помечает исключения и неполноту; списки совпадают во всех слоях.

---

## 3. B3 — Grant без `folderId`

**Дизайн-fix:** `SECURITY-FIX-DESIGN.md §3.B3`; статус плана `CLOSED-BY-PLAN`, код `OPEN`.

**Вердикт: подтверждён полностью.**

### Факты кода

- `harness-app/src/main/bridge.ts:128-134` — `const folder = folderId ? this.folder(folderId) : undefined;`; grant проверяется только внутри `if (folder && spec?.grant ...)`.
- `harness-app/src/shared/ipc.ts:65-66` — `invoke`/`stream.start` принимают `folderId?`; `bridge.ts:229-238` передаёт его как есть.
- `harness-app/src-tauri/src/bridge.rs:224-231` — та же логика `if let (Some(f), Some(req_grant))`; `src-tauri/src/ipc.rs` — `folder_id` опционален.
- `harness-app/src/shared/bridge-contract.json` — 34 операции; grants `preview/diff/apply`; `task.run` требует `preview`, `sync.upload` — `preview`, `sync.apply` — `diff`, `sync.rollback` — `apply`; `cycle.*` отсутствует (подтверждает `ARCHITECTURE.md:15,228`).
- Без `folderId` `bridge.ts:141` берёт `sessionDir/desktop.toml`, а `bridge.rs:255` — `session_dir/desktop.toml`; если файл существует, CLI выполняется без grant.
- `harness-app/src/shared/contract.ts:41-46` — `ContractError` не имеет поля `category`, а `bridge.ts:254-264` (`isBridgeError`) требует `"category" in value`: в Electron все ошибки `parseRequest`/`buildCommand`/`guard.ts` теряют `category`/`code` и превращаются в `protocol/bridge_error` (в отличие от Tauri `invalid_request`/`forbidden`).
- `bridge-contract.json:813` (`code.search`) использует `{workspace}`, отсутствующий в `BuildContext` (`contract.ts:146-168`, `contract.rs:273-317`) — безусловный `invalid_contract`.

### Влияние

Renderer может вызвать `sync.upload`, `sync.apply`, `sync.rollback` или `task.run` без папки и без preview/diff, мутирующие `desktop.resources.set`/`execution.policy.set`/`server.*` остаются под тихим fallback `desktop.toml`, Electron искажает ошибки валидации в `protocol/bridge_error`, а `code.search` ломается в обоих host. Даже если `desktop.toml` отсутствует, это ошибка конфигурации, а не отказ по grant.

### Точный fix

1. В общем валидаторе (`ipc.ts`/`ipc.rs` + `contract.ts/contract.rs`): если `spec.grant` задан, `folderId` обязателен; иначе `invalid_request`/`forbidden` **до** spawn. Добавить `category` в `ContractError` (и обработку в `bridge.ts:254`) и `{workspace}` в `BuildContext` TS/Rust (строго из `assertBoundFolder`).
2. Для workspace/ssh-операций `folderId` обязателен всегда; ops без папки — только не-мутирующий allowlist (`doctor`, `parity.catalog`, `server.status`, ...); для мутирующих `desktop.resources.set`/`execution.policy.set`/`server.*` запретить fallback на `desktop.toml` и требовать `confirmation:"native"`.
3. `cycle.start` — grant `cycle` (folder, TTL, one-shot); `cycle.stop` — по `cycle`, принадлежащему folder; операции добавить в контракт (фаза 3).
4. Одинаковое поведение Electron/Tauri; contract-test по всем 34 операциям с `folderId` и без.

### Тест

- `harness/tests/test_desktop_bridge_protocol.py::test_granted_op_requires_folder` (сейчас в файле **нет** ни одного теста на grant/folder — проверено grep).
- `test_desktop_bridge_protocol.py::test_cycle_start_requires_grant`
- `test_desktop_bridge_protocol.py::test_cycle_stop_wrong_folder`
- `harness-app/tests/bridge.test.ts::granted_op_without_folder_is_forbidden`
- Tauri unit/integration + parity test (B7).

### Зависимость

B7 (parity), `bridge-cycle` фаза 3, B4 (renderer не передаёт argv/путь).

### Остаточный риск

Grant привязан к folder+staging, не к конкретным файлам; TTL/часы; `desktop.toml` fallback остаётся для негрантовых ops; владелец сам выбирает папку (guard отклоняет symlink при bind).

### Gate

Нет пути, где grant-операция выполняется без folder и grant; нет spawn CLI для такого запроса; одинаково в обоих host.

---

## 4. B4 — CLI path, stderr и owner password в renderer

**Дизайн-fix:** `SECURITY-FIX-DESIGN.md §3.B4`; статус плана `CLOSED-BY-PLAN`, код `OPEN`.

**Вердикт: подтверждён полностью** (с уточнением: Tauri редактирует stderr, Electron — нет).

### Факты кода

- `bridge.ts:51-58` — `appInfo()` возвращает `cli: this.opts.cli`; `ipc.ts` `AppInfo` содержит `cli`; `renderer/core/LeftDock.tsx:28` показывает `info.cli`.
- `ipc.ts:34-40,48` — `InvokeResult.stderrTail` и `BridgeEvent.state.stderrTail`; `bridge.ts:234` отправляет tail в событие; `renderer/studio/review.ts:27` читает `result.stderrTail`; `InvokeResult.text` (stdout) также уходит в renderer.
- `ipc.ts:62` — `auth.set` принимает `password`; `bridge.ts:65-68,145` хранит в памяти и передаёт дочернему процессу как `HARNESS_OWNER_PASSWORD`; при этом `runner.ts:39` (`{ ...process.env }`), `runner.rs:99-103` и `bridge.ts:145`/`bridge.rs:265` передают `HARNESS_OWNER_PASSWORD` и весь `env` **всем** CLI-командам.
- `bridge-contract.json:122,256,688-806` — `--params-json {paramsJson}` (`parity.*`), `--settings-json` и `task.steer` `{text}` передаются через `argv` (`/proc/<pid>/cmdline`).
- `bridge.ts:105`/`bridge.rs:170-173` (`configFor`) пишут `<id>.toml` неатомарно; `bridge.ts:138-139`/`bridge.rs:191` не проверяют `0600`/no-symlink для `keyFile`; `main/index.ts:29-31` не валидирует host/control-chars для `shell.openExternal`.
- `sync_transport.py:1476` (`unified_diff`), `cli.py:1772` (`review session -o` без `redact`/atomic/secret-check), `loop.py:612-619` (`crash-*.txt` не `0600`), `safety.py:42-49` (не чистит PEM/URI-userinfo/literal password и расходится с `runner.rs:34-56`) допускают утечку секретов.
- Tauri: `src-tauri/src/bridge.rs:88-103` — `app_info.cli`; `ipc.rs:263-274` — `auth.set`; `bridge.rs:264-266` — env; `bridge.rs:598` — `stderr_tail` в state event. `runner.rs:38-60,238` — Tauri **редактирует** stderr/error, но не `frames`/`text`; Electron `main/runner.ts:74,117` — **без redaction**.

### Влияние

XSS/скомпрометированный UI получает путь к CLI (полезно для атаки), хвост stderr (пути, иногда секреты) и может задать пароль владельца в env дочернего процесса; секретные параметры и переменные окружения утекают через `argv`, полный `env`, `unified_diff`, экспорт и `crash-*.txt`. Это не должно быть полномочием renderer.

### Точный fix

1. Убрать `cli` из `AppInfo` DTO (оставить `profile`); путь — только main/лог с redaction.
2. `stderrTail` не пересекает IPC; main логирует redacted tail; renderer получает типизированный `BridgeError{category,code,message}`; `text` — только для явно объявленных ops и с redaction (или убрать из DTO).
3. Пароль — только через защищённый ввод main/OS keychain; renderer не вызывает `auth.set`; дочерние CLI получают очищенный `env` (`env_clear()` allowlist), а `HARNESS_OWNER_PASSWORD` передаётся только серверным/auth операциям; env не логируется; очистка при закрытии.
4. Перенести `paramsJson`/`settingsJson`/steer `text` из `argv` в `stdin`; писать `configFor` атомарно (`0600`); проверять `lstat`/`0600` для `keyFile`; валидировать URL/host/control-chars в `openExternal`.
5. Redaction parity (с PEM/URI-userinfo/literal password) для `stderr`, `frames`, `text`, `unified_diff`, `export_session_markdown` и `crash-*.txt` (`0600` atomic).
6. Тест на отсутствие секретов в событиях и DTO.

### Тест

- `harness-app/tests/bridge.test.ts::app_info_has_no_cli_path`
- `harness-app/tests/ipc-contract.test.ts::invoke_result_has_no_stderr`
- `test_owner_password_never_from_renderer`
- Tauri unit test + type-level тест, что `AppInfo`/`InvokeResult` не содержат `cli`/`stderrTail`.
- Негатив: XSS-подобный вызов `auth.set` → `forbidden`/`invalid_request`.

### Зависимость

B7 (parity), DTO-версия контракта, keychain-дизайн (фаза 3), B6 (UI режима), N3 (renderer-side confirmation).

### Остаточный риск

XSS по-прежнему может вызывать разрешённые операции; stdout `text` может содержать данные репозитория; pattern-redaction неполон (токены без известного формата); пароль живёт в памяти main до закрытия.

### Gate

В IPC-полезной нагрузке нет CLI path, stderr, env и секретов; пароль никогда не приходит из renderer.

---

## 5. B5 — Stop, child и честный `aborted`

**Дизайн-fix:** `SECURITY-FIX-DESIGN.md §3.B5` (и `§4.N4`); статус плана `CLOSED-BY-PLAN` для phase-2 минимума, код `OPEN`.

**Вердикт: подтверждён полностью.**

### Факты кода

- `loop.py:457-466` — `_stop_requested()`; `loop.py:468-470` — `_stopped()` → `_finish("stopped", ..., True, ...)`; `partial=True` — единственный сигнал.
- `loop.py:125-141` — `Report` не содержит `aborted`, `effect`, `aborted_step`; `loop.py:408-414` — `_finish` не различает graceful/interrupt.
- `loop.py:509,514` — проверки в начале шага и перед моделью; `loop.py:546,564` — после модели только при `stop_after_model`; `loop.py:693-760` — `_execute` не проверяет stop перед tool call. `cli.py:694` включает `stop_after_model` для `run`, но не для всех путей.
- `harness/src/harness/children.py:113-155` — `wait_children` запускает daemon-потоки и `join()`; отмены/kill нет; writer-ребёнок выполняется синхронно (`:139-143`).
- `children.py:71-75` — лимит по `_spawn_attempts` (кумулятивно) с сообщением «одновременно не более N»; `:109-111` восстанавливает `_spawn_attempts`, уменьшения нет.
- `harness/src/harness/handoff.py:94-101` — `TerminalStatus` не содержит `waiting_user` (и по `PROTOCOL.md §6.1` `waiting_user` — non-terminal состояние, поэтому в `TerminalStatus` **не** добавляется); `stopped` не различает graceful/interrupt; `_waiting_report` (`loop.py:655-660`) даёт `partial=True`.
- `harness-app/src-tauri/src/runner.rs:132-136,184-224` при таймауте убивает только прямой PID (не process group) и не делает `abort()` на `stderr_task`; Electron `detached:false` не изолирует группу; `hooks.py:170` не изолирует процесс.

### Влияние

«Стоп» оставляет child-потоки/процессы работать; итог не говорит, был ли шаг прерван и был ли эффект; UI может принять остановку за успех; `max_children` блокирует новые партии после завершённых.

### Точный fix

1. `StopMode = graceful|interrupt` + `CancelToken`, проверяемый перед каждым tool, внутри tool где возможно; иначе `stop.deferred` (в host при `stop.deferred` отменяется короткий `interrupt_grace_ms` = 2000 мс с переходом на graceful budget).
2. `Report`/событие: `aborted: bool`, `effect: none|applied|unknown`, `aborted_step`; `_finish`/checkpoint/handoff пишут их; `stopped aborted:false` ≠ `stopped aborted:true`; `TerminalStatus` остаётся без `waiting_user`.
3. `ChildManager` + `hooks.py`: per-child handle, stop event, timeout на join, пометка `aborted/partial`; никаких untracked daemon-потоков; изоляция process group на POSIX (`start_new_session=True`, `detached:true` + kill `-pgid` в Node, `process_group(0)` + `stderr_task.abort()` в Rust).
4. `max_children`: считать активных и уменьшать при завершении **или** переименовать в `max_spawn_total` и исправить сообщение.
5. Host-level stop: `stream.stop` должен убивать child (см. N4).

### Тест

- `harness/tests/test_stop_interrupt.py::test_stop_does_not_leave_child_running`
- `::test_aborted_is_not_passed`
- `::test_max_children_per_batch`
- `::test_stop_before_execute_skips_tool`
- `test_handoff.py::test_aborted_effect_fields_and_waiting_user_non_terminal` (вместо несуществующего `TerminalStatus.waiting_user`).

### Зависимость

`SCOPE.md:34` ставит `stop(interrupt)` в фазу 6, а `SECURITY-BLOCKERS.md §2` требует B5 до live writes — **конфликт планирования**, см. C1. `ENGINE-PLAN.md §6`, `PROTOCOL.md §6.3`, B7 (close/stop), N4.

### Остаточный риск

Синхронный Python/OS-вызов нельзя прервать посреди syscall; серверные задачи и внешние процессы могут продолжить работу; `effect=unknown` при краше; LLM уже мог инициировать side effect.

### Gate

После stop нет работающих child; прерванный шаг не `passed`; `aborted`/`effect` записаны; `max_children` соответствует обещанию.

---

## 6. B6 — Permission mode как enum

**Дизайн-fix:** `SECURITY-FIX-DESIGN.md §3.B6`; статус плана `CLOSED-BY-PLAN`, код `OPEN`.

**Вердикт: подтверждён полностью.**

### Факты кода

- `harness-app/src/renderer/studio.tsx:126` — `permissionMode:t("Local","Локально")` — значение зависит от языка.
- `harness-app/src/renderer/workspace.tsx:93` — `useState("smart")` — другой путь/экран, другое значение.
- `harness-app/src/renderer/shell/Composer.tsx:60` — строка показывается как есть; `settings/ModelsPolicySection.tsx:91` — тоже.
- В shared-контракте нет `PermissionMode`; `read_only|ask|full` отсутствуют; UI-тест `tests/ui/conversation-local.test.tsx:26` уже использует `permissionMode: "Ask"` как значение — доказательство, что локализованная строка живёт в данных.
- `children.py:14` включает `browser_open`/`web_*` в `READ_ONLY`; `loop.py:929-939` при `resume_task` берёт `role = cp.get("role", "lead")` (эскалирует при отсутствии поля) и не хранит `permission_mode`/`allowed_tools` в `checkpoint.json`; `memory_runtime.py:75-95` и `skills.py:138` вставляют записи в `<hidden_prompt>` внутри system-сообщения (`loop.py:234`) без экранирования `</hidden_prompt>`.
- `SECURITY-BLOCKERS.md` и `PLAN.md:91` требуют enum и mapping; кода нет.

### Точный fix

1. Тип `PermissionMode = "read_only" | "ask" | "full"` в shared contract (TS + Python enum); отображаемая строка — отдельно (i18n), не значение.
2. Mapping: `read_only → careful + READ_ONLY_TOOLS = {"read","search_files","skill_view","code_search","wait_children"}` (без `write`/`spawn`, без `browser_open`/`web_*` и с запретом MCP по `D29`); `ask → careful`; `full → ultra`; `never` отсутствует.
3. В `checkpoint.json` и `resume_task` сохранять и валидировать `role` (default `"researcher"`, не `"lead"`), `permission_mode` и `allowed_tools`; вставки памяти/скиллов перенести в `<untrusted_content>` с экранированием закрывающих тегов.
4. Renderer передаёт enum; main валидирует (`invalid_request` на неизвестное); bridge передаёт в CLI/`cycle.permission`.
5. Удалить `"smart"`/`"Локально"` как значения mode; оставить только label.

### Тест

- `harness-app/tests/protocol-contract.test.ts::permission_mode_enum`
- `harness/tests/test_permissions_matrix.py::test_ui_mode_mapping`
- `test_permissions_matrix.py::test_resume_task_preserves_role_and_mode`
- `tests/ui` — selector отдаёт enum, а не локализованную строку; смена языка не меняет значение.

### Зависимость

B1 (engine-режимы), B3/B4 (передача через bridge), N3 (main-side validation).

### Остаточный риск

Ошибка mapping (например, `read_only` всё ещё разрешает `web_fetch`, см. N5); владелец может выбрать `full`; UI-label может ввести в заблуждение.

### Gate

В протоколе только enum; ни одна локализованная строка не управляет правами; unknown → `invalid_request`.

---

## 7. B7 — Tauri parity, license, close

**Дизайн-fix:** `SECURITY-FIX-DESIGN.md §3.B7` (и `§4.N6`); статус плана `CLOSED-BY-PLAN` для foundation, код `OPEN`.

**Вердикт: подтверждён частично; один факт опровергнут.** Общий контракт уже один: `src-tauri/src/contract.rs:8` делает `include_str!("../../src/shared/bridge-contract.json")`. Не хватает не «контракта для Tauri», а parity-тестов, единого валидатора, license и close-handler.

### Факты кода

- `src-tauri/src/{bridge,ipc,runner}.rs` — второй host с теми же операциями; grant-логика продублирована (`bridge.rs:224-231`); `app_info` отдаёт `cli` (`bridge.rs:88-103`); пароль принимается (`ipc.rs:263-274`); `stderr_tail` уходит в событие (`bridge.rs:598`), но `runner.rs:38-60` его редактирует.
- `contract.ts` (`checkParam`, `ContractError` без `category`) и `contract.rs` (`check_param`) — **две реализации** правил над одним JSON; drift-риск и расхождение `category`/`code` (в Electron ошибки валидации деградируют в `protocol/bridge_error`, `{workspace}` для `code.search` отсутствует в обоих `BuildContext`).
- `src-tauri/Cargo.toml:1-9` — нет `license`; `package.json` harness-app — `AGPL-3.0-or-later`, но файла `LICENSE` в `harness-app` нет (есть только `harness/LICENSE`, MIT).
- `src-tauri/src/lib.rs` — нет `on_window_event`/`RunEvent::ExitRequested`/close-checkpoint (и guard от дублирования `CloseRequested` → `ExitRequested`); `harness-app/src/main/index.ts:69-71` — `app.quit()` без `before-quit` и без kill `-pgid` до `app.exit(0)`.
- `src-tauri/tauri.conf.json` — `withGlobalTauri: true`; `capabilities/default.json` — `core:default`, `dialog:default` (см. N6).
- `bridge-contract.json` — `cycle.*` нет; parity-тестов Electron↔Tauri нет; `src-tauri/tests` отсутствует.

### Точный fix

1. Оставить общий JSON, но генерировать/проверять валидаторы из одного описания (schema + contract-test), чтобы правила не дублировались вручную.
2. Parity-тест: одинаковые op/params → одинаковые коды ошибок, grant, отсутствие argv/env/path; Rust integration + Electron fixture на одном наборе кейсов.
3. Close/quit в обоих host: stop → checkpoint → exit; тест закрытия.
4. `Cargo.toml` license + NOTICE; `LICENSE` для `harness-app` (AGPL) и `backend`.
5. Убрать `withGlobalTauri`/лишние capabilities (N6).

### Тест

- `harness/tests/test_desktop_bridge_protocol.py::test_electron_tauri_parity`
- `harness-app/src-tauri` integration: `rpc_app_info_and_auth_and_rejects_unknown_fields` уже есть (`bridge.rs:669-691`), нужны grant/error parity.
- `src-tauri` close test; `bridge.test.ts` тот же fixture.

### Зависимость

B3/B4, close-checkpoint фазы 5, `cycle.*` фазы 3, лицензии `DECISIONS.md §5`.

### Остаточный риск

Drift двух языков; платформенные различия; неподписанные сборки; Tauri global API (N6); отсутствие close-checkpoint до фазы 5.

### Gate

Electron и Tauri проходят один и тот же contract-test; закрытие обоих сохраняет checkpoint; license/NOTICE на месте.

---

## 8. Новые security gaps (не входят в B1–B7)

**Work items:** N1 → `SEC-08`, N2 → `SEC-09`, N3 → `SEC-10`, N4 → `SEC-11`, N5 → `SEC-12`, N6 → `SEC-13`, N7 → `SEC-14` (`core/IMPLEMENTATION-BACKLOG.md`). Код — `OPEN`; план-дизайн — `CLOSED-BY-PLAN` (`SECURITY-FIX-DESIGN.md §4`); live-write gate дополнен N1/N2/N4 (`../SECURITY-BLOCKERS.md §2`). Ни один не «реализован».

| ID | Код | План-дизайн |
|---|---|---|
| N1 | `OPEN` | `CLOSED-BY-PLAN` (`SECURITY-FIX-DESIGN.md §4.N1`) |
| N2 | `OPEN` | `CLOSED-BY-PLAN` (`§4.N2`) |
| N3 | `OPEN` | `CLOSED-BY-PLAN` (`§4.N3`) |
| N4 | `OPEN` | `CLOSED-BY-PLAN` (`§4.N4`) |
| N5 | `OPEN` | `CLOSED-BY-PLAN` (`§4.N5`) |
| N6 | `OPEN` | `CLOSED-BY-PLAN` (`§4.N6`) |
| N7 | `OPEN` | `CLOSED-BY-PLAN` (`§4.N7`) |

### N1. Четыре несовпадающих списка секретов — реальный обход B2

**Дизайн-fix:** `SECURITY-FIX-DESIGN.md §4.N1`; код `OPEN`, план `CLOSED-BY-PLAN`.

**OPEN.** `safety.py:26-28` (компоненты `credentials/secrets/.htpasswd`, префиксы `id_ed25519/id_dsa/id_ecdsa`), `tools.py:28,180-189` (только `.env`, `id_rsa`, `.npmrc`, `.netrc`, `.git-credentials`, `.pem/.key/.p12/.pfx`), `patch.py:22,31` (ещё уже: без `id_rsa`, `.npmrc`, `.netrc`, `.git-credentials`, `.pfx`), `guard.rs:10-17` (`.env`, `.session`, `id_rsa`, `id_ed25519`, `known_hosts`, `credentials.json`), `dontdo/guards/harness_tools.py:25,45` (другой набор). Следствия: `LocalPort.read("id_ed25519")` разрешён; `read("credentials.json")` разрешён; `patch.apply_search_replace("id_rsa", ...)` разрешён; `write("secrets.yaml")` разрешён (B2). Это не «частичный B2», а отдельный класс: нельзя чинить B2, не зафиксировав единый список.
**Fix:** канонический модуль + генерация констант для Rust/TS; parity-тест на одинаковый результат для матрицы путей. **Test:** `test_secret_paths.py::test_matrix_all_layers`. **Residual:** эвристика имён. **Gate:** один версионированный список во всех слоях.

### N2. `LocalPort.write` может писать в `.git/` и конфиги CLI

**Дизайн-fix:** `SECURITY-FIX-DESIGN.md §4.N2`; код `OPEN`, план `CLOSED-BY-PLAN`.

**OPEN.** `tools.py:216-233` не проверяет компонент `.git` и `harness.toml`; серверный `WorkspaceTools` защищает `.git` (`harness_tools.py:25,45`), локальный — нет. Запись в `.git/config` (remote URL), `.git/hooks/*` (0600 не исполняется, но `core.hooksPath`/config), `harness.toml` (следующий запуск CLI читает другой конфиг) — персистентность/эскалация за пределами цикла.
**Fix:** deny компонентов `.git`, `.harness/` (кроме artifacts сессии), `harness.toml`/конфигов CLI; отдельный grant на изменение конфигов; snapshot исключает. **Test:** `test_secret_paths.py::test_vcs_and_config_write_denied`. **Residual:** прочие конфиги (package.json scripts) остаются доступны по дизайну. **Gate:** без отдельного grant нельзя менять VCS-метаданные и конфиг CLI.

### N3. Подтверждение мутаций только в renderer; часть мутаций вообще без grant

**Дизайн-fix:** `SECURITY-FIX-DESIGN.md §4.N3`; код `OPEN`, план `CLOSED-BY-PLAN`.

**OPEN.** `renderer/api/client.ts` (`parity`, `opts.confirmed`) проверяет `action.confirm` **в renderer**; `parity.command/create/versioned` уже содержат `--yes` в argv (`bridge-contract.json`), main не знает, подтверждал ли владелец. `execution.policy.set`, `desktop.resources.set`, `task.steer`, `task.cancel`, `task.cancelTree`, `task.pause/unpause`, `sync.download` не имеют `grant` и могут быть вызваны XSS напрямую через `invoke`. Это обходит не только B3, но и саму идею «владелец увидел эффект».
**Fix:** main-issued one-shot confirmation token/grant для каждой mutation-операции; запретить `folder:"optional"` и тихий `desktop.toml` fallback для мутирующих `desktop.resources.set`/`execution.policy.set`/`server.*`; renderer получает challenge и не может подделать `confirmed`; `--yes` не является подтверждением. **Test:** `bridge.test.ts::mutation_requires_main_side_confirmation`; прямой `invoke("parity.command")` → `forbidden`; policy/resource set → `forbidden` без grant. **Residual:** XSS может запросить карточку; владелец должен кликнуть; UI-spoofing. **Gate:** ни одна mutation-операция не выполняется без main-side grant.

### N4. `stream.stop` — no-op, который возвращает `true`

**Дизайн-fix:** `SECURITY-FIX-DESIGN.md §4.N4`; код `OPEN`, план `CLOSED-BY-PLAN`.

**OPEN.** `bridge.ts:238` — `return this.streams.has(streamId)`; `bridge.rs:618-621` — то же; `runner.ts` не имеет handle для kill (только timeout), `runner.rs` — `kill_on_drop`, но future не отменяется. Пользовательский «Stop» не останавливает CLI; тот работает до timeout.
**Fix:** реестр процессов + `AbortController`/kill с grace (SIGTERM→SIGKILL), честный результат `stopped|not_found`, событие state. **Test:** `stream.stop` убивает child за N мс; после stop нет frames. **Residual:** SIGKILL оставляет temp-файлы; дочерние процессы CLI. **Gate:** stop ⇒ нет работающего child (согласовано с B5).

### N5. SSRF/DNS-rebinding и отсутствие network-gate

**Дизайн-fix:** `SECURITY-FIX-DESIGN.md §4.N5`; код `OPEN`, план `CLOSED-BY-PLAN`.

**OPEN.** `tools.py:48-59` — `_public_http` резолвит хост и проверяет IP, затем `urllib.request.urlopen` (`:68-76`) резолвит **снова** (DNS rebinding); редиректы не перепроверяются; `safety.py:111` относит `web_search`/`web_fetch` к `READ_ONLY_ACTIONS`, поэтому они не требуют подтверждения даже в `careful`; network-gate фазы 1 отсутствует (`PLAN.md:92`). `169.254.169.254` блокируется как link-local только на первом резолве. Кроме того, `skills_marketplace.py:100-125,234-262` (`skills.search` в `bridge-contract.json:824` и CLI `skills install`) разрешает любой `https://` и `http://127.0.0.1|localhost|::1` через голый `urlopen` без `network_gate` и пишет без `O_NOFOLLOW`/atomic; `skills_kb.py:362-382` (`SkillLoader._target`) не проверяет containment/symlink и отдаёт файл в `role:"system"` (`:564`).
**Fix:** валидировать каждый redirect hop, подключаться к проверенному IP (custom opener/peer check), запретить метаданные/loopback/private на всех hops; направить `skills_marketplace` через `network_gate` + `GuardedHTTPConnection` и atomic/`O_NOFOLLOW` запись; добавить containment + `O_NOFOLLOW` и `<untrusted_content>` в `SkillLoader`; для Playwright задавать `service_workers="block"`, отключать WebRTC/`ws://` и документировать невозможность IP-pinning в Chromium без egress-прокси; network-gate — отдельное разрешение, default-deny; тест с redirect на `127.0.0.1` и rebinding-стабом. **Residual:** разрешённый egress может эксфильтровать данные в URL; DLP нет; без proxy Chromium не делает IP-pinning. **Gate:** private/loopback/link-local не достигаются ни на одном hop (включая marketplace); сеть требует явного разрешения.

### N6. Tauri отдаёт renderer глобальный `__TAURI__` сверх preload

**Дизайн-fix:** `SECURITY-FIX-DESIGN.md §4.N6`; код `OPEN`, план `CLOSED-BY-PLAN`.

**OPEN (требует проверки ACL).** `src-tauri/tauri.conf.json` — `withGlobalTauri: true`; `capabilities/default.json` — `core:default`, `dialog:default`; Electron preload отдаёт ровно `rpc`/`onEvent` (`src/preload/index.ts`). Это шире заявленного «renderer видит только два метода» и расходится с Electron; при XSS поверхность Tauri-хоста больше (event/window/path/dialog API).
**Fix:** `withGlobalTauri:false`, минимальные capabilities, собственный invoke-wrapper; parity-тест, что renderer-surface совпадает; проверка `event.senderFrame`/window в обоих host. **Residual:** Tauri core API при включении; платформенные различия. **Gate:** surface renderer одинаков в Electron и Tauri.

### N7. `TurnCheckpointStore`: доверие manifest и незадействованность в цикле

**Дизайн-fix:** `SECURITY-FIX-DESIGN.md §4.N7`; код `OPEN`, план `CLOSED-BY-PLAN`.

**OPEN.** `patch.py:183-202` — `undo()` берёт `checkpoint_id` из `/undo` (`tui/chat_repl.py:417-421`) и `blob` из manifest без проверки на basename/containment: подделанный/чужой manifest может привести к чтению файла вне state root и записи его в workspace; store не подключён к `AgentLoop` (snapshot фазы 1 — code-absent). `save()` при секретном пути падает, а не помечает неполноту (см. B2).
**Fix:** regex на id, `blob` только basename, containment check, atomic undo; подключить канонический snapshot/rollback к циклу. **Test:** `test_rollback_path_traversal_rejected`, `test_snapshot_wired_to_loop`. **Residual:** локальный злоумышленник с доступом к state dir (0600). **Gate:** ни один путь вне state root не читается/пишется; snapshot интегрирован.

---

## 9. Конфликты документов, которые надо решить до закрытия gate

- **C1. B5 vs SCOPE — решено.** Минимальные `aborted/effect` + per-child stop — **фаза 2 foundation** (`SCOPE.md §1` phase 2, `PLAN.md` `stop-child`); полный `stop(interrupt)`/UI — фаза 6. Live-write gate требует только phase-2 минимум (B5), не полный interrupt.
- **C2. B7 vs SCOPE — решено.** Close-checkpoint foundation — фаза 1/3 (`SCOPE.md` phase 1, `PLAN.md` `tauri-parity`), полный lifecycle (resume/deadline/close UX) — фаза 5. Gate B7 требует foundation, а не весь lifecycle.
- **C3. B2 и «тот же список» — решено.** Канонический secret-deny list — `../SECURITY-BLOCKERS.md §1 B2` (N1, `SEC-08`); `read`/`write`/`patch`/`snapshot` обязаны импортировать один модуль. Формулировка «тот же список, что read/patch» заменена таблицей.
- **C4. B7 «Tauri не учтён в контракте» — опровергнуто.** `contract.rs:8` встраивает тот же JSON; реальная проблема — два валидатора, отсутствие parity-тестов/close/license (B7, `SEC-07`/`SID-06`), а не отсутствие контракта.
- **C5. Test manifest.** `PLAN.md:235-241` ссылается на тесты, которых нет: `test_permissions_matrix.py`, `test_atomic_write.py`, `test_stop_interrupt.py` отсутствуют; в `test_desktop_bridge_protocol.py` нет grant/folder-тестов. При этом `test_approval_mode.py:52-57` закрепляет B1. «Зелёные» тесты не доказывают закрытие.
- **C6. Серверный режим.** `server_runtime.py:370-373` не имеет approval-канала; `ServerToolPort` пишет при `allow_write=True` по умолчанию. B1 должен явно покрыть серверный путь или серверные записи должны быть запрещены до отдельного решения.

---

## 10. Live-write gate (по `SECURITY-BLOCKERS.md §2`)

Статусы ниже — **gate/evidence**, а не план: код `OPEN` (или `NOT RUN`) до коммита и лога. Дизайн-fix и порядок — `SECURITY-FIX-DESIGN.md`; `CLOSED-BY-PLAN` не открывает ни одну строку этой таблицы.

| Пункт | Статус | Доказательство |
|---|---|---|
| B1 fail-closed, explicit mode | **OPEN** | нет коммита/лога; тест закрепляет баг |
| B2 secret deny + atomic + snapshot | **OPEN** | нет тестов; списки расходятся |
| B3 grant без folder невозможен | **OPEN** | нет grant/folder-теста |
| B4 нет cli/stderr/env в renderer | **OPEN** | нет тестов; DTO всё ещё содержит |
| B5 stop child + aborted/effect | **OPEN** | нет тестов; полей нет |
| B6 permission enum | **OPEN** | в UI локализованная строка |
| B7 Tauri parity + close checkpoint | **OPEN** | parity/close тестов нет |
| snapshot/atomic/rollback/network-gate фазы 1 | **NOT RUN / code-absent** | `PLAN.md:85-93` |
| N1 единый secret list | **OPEN** | `SEC-08`; списки расходятся |
| N2 `.git`/CLI-конфиги не пишутся | **OPEN** | `SEC-09` |
| N4 `stream.stop` убивает child | **OPEN** | `SEC-11` |
| Evidence: коммит, окружение, команда, passed/failed/skipped | **нет** | аудит только чтением |
| Feature flag `cycles=real` выключен | **не подтверждено** | нет evidence |

Любой неотмеченный пункт = live writes запрещены.

---

## 11. Остаточные риски после закрытия B1–B7

Полный residual-risk register с мерами — `SECURITY-FIX-DESIGN.md §5.6`; ниже — сводка.

1. **Prompt injection** и намерение модели: approval-gate не делает модель безопасной; `read_only`/`ask` снижают, но не устраняют.
2. **Эвристики** danger/secret/redaction: неизвестные форматы токенов, секреты в содержимом, имена без шаблона.
3. **Symlink/hardlink TOCTOU** в `LocalPort` и `patch` (серверный путь уже `openat/O_NOFOLLOW`).
4. **Renderer XSS** остаётся доверенным для разрешённых операций; B4/N3 сужают полномочия, но не устраняют XSS.
5. **Owner fatigue**: подтверждения могут нажиматься без просмотра; нужен diff/effect preview.
6. **Host parity** (Electron/Tauri) и платформенные различия; неподписанные сборки.
7. **Серверный режим** — отдельная модель доверия; текущий runtime без approval-канала.
8. **Данные в stdout/stderr** и артефактах; redaction — страховка, не гарантия.

---

## 12. Что проверено и чего не делалось

**Прочитано:** `../SECURITY-BLOCKERS.md`, `../SCOPE.md`, `../PLAN.md`, `../ARCHITECTURE.md`; `harness/src/harness/{safety,loop,tools,patch,children,cli,handoff,session,hooks,server_runtime,server_tools,offline_worker}.py`; `harness-app/src/{main/index.ts,main/bridge.ts,main/runner.ts,main/guard.ts,preload/index.ts,shared/ipc.ts,shared/contract.ts,shared/bridge-contract.json,renderer/api/client.ts,renderer/studio.tsx,renderer/workspace.tsx,renderer/core/LeftDock.tsx,renderer/studio/review.ts}`; `harness-app/src-tauri/src/{bridge,ipc,runner,guard,contract,lib}.rs`; `harness-app/src-tauri/{Cargo.toml,tauri.conf.json,capabilities/default.json}`; `dontdo/guards/harness_tools.py`; тесты `harness/tests/test_approval_mode.py`, `harness/tests/test_desktop_bridge_protocol.py`, `harness-app/tests/{bridge,ipc-contract}.test.ts`, `harness-app/tests/ui/conversation-local.test.tsx`.

**Не делалось:** код не менялся; тесты не запускались; live writes, сеть, секреты, SSH не использовались; Tauri/Electron не собирались. Все утверждения о поведении — статическое чтение, а не результат прогона.

**Как фиксировать закрытие:** только `CLOSED` с коммитом и логом `passed/failed/skipped`; негативный кейс обязателен; без evidence — `OPEN`, не «partial security».
