# Sqwidix v0.0.2 — SECURITY BLOCKERS

**Статус:** аудит документации и кода на 2026-11-30. Ничего не запускалось, не менялось, сеть/секреты не использовались. Все пункты **OPEN**.
**Правило:** пока хотя бы один пункт §1 OPEN, **live writes в пользовательской папке запрещены**. Разрешены только fake-core, temp-workspace и read-only проверки. Это не «реализовано» и не «приемлемый риск»: это gate.

Связанные документы: `SCOPE.md` (фазы), `PROTOCOL.md` (канонические сообщения), `DECISIONS.md §5` (лицензии), `PLAN.md §Фаза 1` и `core/IMPLEMENTATION-BACKLOG.md §11` (live-write gate).
**Дизайн-fix:** `core/SECURITY-FIX-DESIGN.md` — точные файлы/функции/контракт, порядок, зависимости, тесты, gate, rollback и residual risk для B1–B7 и N1–N7. Статус плана каждого пункта — `CLOSED-BY-PLAN`; код остаётся `OPEN`, `CLOSED` не присвоен ни одному пункту, live-write gate не открыт.

## 1. Блокеры

### B1. Approval fail-open: `never` и неизвестный режим обходят hard floor

**Дизайн-fix:** `core/SECURITY-FIX-DESIGN.md §3.B1`; статус плана `CLOSED-BY-PLAN`, код `OPEN`.

**Факты кода:**
- `harness/src/harness/safety.py:119-136` — `needs_confirmation()`: `if mode == "never": return None` **до** проверки `danger/secret`; неизвестный режим тоже возвращает `None` (последняя строка).
- `harness/src/harness/loop.py:801` — `Deps.approval_mode: str = "never"`; `Shared` (`loop.py:163`) — тоже `"never"`.
- `harness/src/harness/cli.py:162-181` — у `harness run` нет `--mode`, но есть `--intake ultra` и `--auto-mode` (`:178-181`); `--mode` есть только у `chat` (`cli.py:187`), default `smart`; в `harness local run` (`cli.py:329,1858`) `--mode` уже занят как boolean flag показа режима.
- `loop.py:722-743` — `danger`/`secret` вычисляются, но `needs_confirmation("never", ...)` уже вернул `None`; кроме того, `PreToolUse` стоит **после** `danger_reason`/`secret_reason`, `confirm` и `JevGate`, а `pre_res.updated_input` (`:740-741`) подменяет `action` без `actions.validate()` и без повторного hard floor/confirm/JEV.
- `harness/src/harness/hooks.py:170-180` — при `OSError`/`SubprocessError` (timeout) command-hook возвращает `allow=True` (fail-open) и наследует полный `os.environ` (включая `HARNESS_OWNER_PASSWORD`).

**Влияние:** локальный `run`/sidecar без явного режима выполняет запись, удаление и работу с секретами без подтверждения; `PreToolUse` может обойти hard floor/`confirm`/JEV подменой параметров, а сбой/таймаут хука пропускает действие и сливает секреты окружения. `never` — не «тихий full-auto», а обход жёсткого пола.

**Обязательное исправление:**
1. Убрать `never` из UI и из допустимых значений, которые может выбрать пользователь; оставить только для тестового стенда с явным флагом и отдельным предупреждением. Развести `local run --show-mode` и `--mode careful|ultra`; покрыть `--intake`/`--auto-mode` тем же контуром без `never`.
2. `needs_confirmation` — fail-closed: неизвестный режим → подтверждение/deny, не `None`.
3. Сначала hard floor (`danger/secret`), потом режим; `never` не может его отменить. `PreToolUse` при `updated_input` обязан заново прогонять `actions.validate() → allowlist → hard floor → confirm → JEV` (либо `updated_input` запрещается); `hooks.py` обязан быть fail-closed (`allow=False, decision="deny"`) и запускать процесс с очищенным `env`.
4. У `run`/sidecar должен быть обязательный engine-режим (`careful`/`ultra`), без default `never`.
5. Тест: `test_permissions_matrix.py::test_unknown_mode_fails_closed`, `test_never_cannot_bypass_hard_floor`, `test_run_requires_explicit_mode`, `test_pre_tool_use_revalidates_hard_floor`, `test_hook_failure_fails_closed`.

**Gate:** без явного режима ни один mutating tool не выполняется; `never` недостижим из UI/конфига пользователя.

---

### B2. `LocalPort.write` не защищает `.env` и секретные пути

**Дизайн-fix:** `core/SECURITY-FIX-DESIGN.md §3.B2` (и `§4.N1`/`§4.N2`); статус плана `CLOSED-BY-PLAN`, код `OPEN`.

**Вердикт:** подтверждён, но список секретов **не один**: `tools.read`, `tools.write`, `patch`, `safety` и Rust-guard расходятся (см. N1). Нельзя чинить B2 «тем же списком, что read/patch», пока такого списка нет.

**Факты кода:**
- `harness/src/harness/tools.py:216-231` — `write()` проверяет выход за workspace и служебный каталог сессии, затем `target.write_text(...)` + `chmod 0600`. Проверки `looks_like_secret_path`/`SECRET_NAMES` здесь **нет**.
- `tools.py:170-214` — `read()` проверяет неполный список секретов (`id_ed25519`, `id_dsa`, `id_ecdsa`, `credentials.json`, `secrets.yaml`, `.htpasswd` не блокируются), при `ImportError` на `dontdo.guards.secrets` (`tools.py:198-203`) молча глотает ошибку и возвращает **нередактированный** текст без `safety.redact`, а `untrusted()` (`tools.py:43-45`) не экранирует `</untrusted_content>`.
- `tools.py:235-247` (`LocalPort.search_files`) и `code_search.py:202-244,301` (`sniper_search` для `code.search` из `cli.py:1975`) не проверяют выход за `workspace`/`_is_protected`, симлинки (`leak.py -> .env`), `secret_paths` и не вызывают `redact()` на `snippet`.
- `harness/src/harness/safety.py:75-86` — `secret_reason` ловит `.env` только как approval-причину; в режиме `never` (B1) она не спрашивается.
- `harness/src/harness/patch.py:25-33` — `_safe_workspace_path` **блокирует** `.env`/`.session`/`.key`/`.pem`/`.p12`; **не** блокирует `id_rsa`/`id_ed25519`/`.npmrc`/`.netrc`/`.git-credentials`/`credentials`/`secrets`/`.pfx`; `apply_unified_diff`/manifest пишут `write_text` (`:115,157`), без atomic.
- `dontdo/guards/harness_tools.py` уже делает atomic (temp+`O_EXCL`+`fsync`+`replace`+`fsync(dir)`), но это серверный порт, не `LocalPort`.

**Канонический secret-deny list (единственный для read/write/patch/snapshot и parity TS/Rust):**

| Категория | Значения |
|---|---|
| Компоненты пути | `.env`, `.npmrc`, `.netrc`, `.htpasswd`, `.git-credentials`, `credentials`, `secret`, `secrets`, `.git` |
| Префиксы имени | `.env.`, `id_rsa`, `id_ed25519`, `id_dsa`, `id_ecdsa` |
| Суффиксы имени | `.pem`, `.key`, `.p12`, `.pfx`, `.session` |
| Точные имена | `harness.env`, `harness-notify.env`, `github_pat`, `authorized_keys`, `known_hosts`, `credentials.json`, `secrets.yaml` |

- Единственный read-allowlist: `.env.example`, `.env.sample`, `.env.template`, `.env.dist`, `*.pub`, `public.pem` — **только чтение**, в запись/патч не входят.
- Нормализация и hardlinks: в проверке пути обязательны `unicodedata.normalize("NFKC", ...)` и запрет `:` (NTFS ADS) / control-chars. Запрещено вызывать `.resolve()` **до** `lstat`: обход ведётся пошагово от корня workspace через `dir_fd` (`O_NOFOLLOW | O_DIRECTORY`), с проверкой `st_nlink == 1` и `st_dev` (иначе hardlink на `.env` читается через `LocalPort.read` и попадает в `base_sha256`/snapshot).
- Один модуль-источник (`harness/secret_paths.py`; при реализации имя подтвердить) + сгенерированные константы для Rust/TS; тест parity запрещает расхождение.
- `LocalPort.write` вызывает тот же deny **до** resolve/write, независимо от режима; `patch._safe_workspace_path` не ослабляется, а приводится к канону; snapshot исключает и пишет `excluded:[...]`, `complete:false`, а не падает.

**Atomic write:** пошаговое открытие от workspace через `dir_fd` (`O_NOFOLLOW | O_DIRECTORY`, создание родителей тоже на `dir_fd`), проверка `st_nlink == 1` и `st_dev`, temp в том же каталоге, `O_EXCL`/`0600`, запись, `fsync`, `rename`, `fsync(dir)`, `base_sha256`/`result_sha256`; применить в `LocalPort.write`, `patch.apply_search_replace`, `patch.apply_unified_diff`, manifest и undo. `chmod 0600` после записи не считается atomic.

**Влияние:** агент/скилл может перезаписать `.env`, ключи, `id_rsa`, `.npmrc`, `.git-credentials`; `chmod 0600` не спасает содержимое; откат/снимок для такого файла неполный; разные списки дают обход через `id_ed25519`/`.pfx`/`authorized_keys`.

**Обязательное исправление (полный fix, не «частичный B2»):**
1. Ввести единый `secret_paths`-модуль с таблицей выше; импортировать в `tools`, `safety`, `patch`, `dontdo`, Rust-хост (или генерировать константы из JSON).
2. В `LocalPort.write` — безусловный deny секретных путей/компонентов `.git` (см. N2), независимо от режима.
3. `patch.apply_*` — тот же deny + atomic write; manifest/undo тоже atomic.
4. Atomic write helper по спецификации выше; без него live writes запрещены.
5. Снимок исключает секреты и `.git`, явно показывает `excluded/complete:false`; исключение не превращается в отказ всего snapshot.
6. Тесты: `test_atomic_write.py::test_secret_path_write_denied`, `::test_patch_atomic_write`, `::test_env_not_in_snapshot`; `test_secret_paths.py::test_secret_list_parity_py_ts_rs`, `::test_matrix_all_layers`; негативные `..`/symlink/hardlink/`.env.`/`.pfx`.

**Gate:** запись в секретный путь невозможна ни одним tool; `.env` не появляется в снимке/логе; списки совпадают во всех слоях; каждая live-запись atomic с хешами.

---

### B3. Grant проверяется только при наличии `folderId`

**Дизайн-fix:** `core/SECURITY-FIX-DESIGN.md §3.B3`; статус плана `CLOSED-BY-PLAN`, код `OPEN`.

**Факты кода:**
- `harness-app/src/main/bridge.ts:128-134` — `const folder = folderId ? this.folder(folderId) : undefined;` и `if (folder && spec?.grant && !this.hasGrant(...))`. Если `folderId` не передан, проверка grant не выполняется.
- `bridge.ts:229` (`invoke`) и `bridge.ts:230-234` (`stream.start`) принимают `op`+`params` без обязательного `folderId`.
- Tauri-хост повторяет ту же логику: `harness-app/src-tauri/src/bridge.rs:224` — `if let (Some(f), Some(req_grant)) = (&folder, &spec.grant)`.
- `bridge-contract.json` содержит grants `preview/diff/apply`, но не содержит `cycle`; 34 операции, `cycle.*` нет.
- `harness-app/src/shared/contract.ts:41-46` — `ContractError` не имеет поля `category`, а `bridge.ts:254-264` (`isBridgeError`) требует `"category" in value`: любая ошибка `parseRequest`/`buildCommand`/`guard.ts` в Electron превращается в `protocol/bridge_error`, тогда как `src-tauri/src/{ipc,contract,guard}.rs` отдают `invalid_request`/`forbidden`.
- `bridge-contract.json:813` (`code.search`) использует `{workspace}`, отсутствующий в `BuildContext` (`contract.ts:146-168`, `contract.rs:273-317`) — безусловный `invalid_contract` в обоих host.

**Влияние:** renderer может вызвать операцию, требующую grant, без папки и без предварительного preview/diff, мутирующие `desktop.resources.set`/`execution.policy.set`/`server.*` остаются доступны через fallback на `desktop.toml`, а Electron теряет `category`/`code` всех `ContractError` и ломает `code.search` в обоих host.

**Обязательное исправление:**
1. Если у операции есть `grant`, `folderId` обязателен; иначе `forbidden`/`invalid_request`, без запуска CLI. Запретить `folder:"optional"` и тихий fallback на `desktop.toml` для мутирующих `desktop.resources.set`/`execution.policy.set`/`server.*` (требовать `confirmation:"native"`).
2. `cycle.start` требует grant `cycle` (scope folder, TTL, one-shot; списывается атомарно до `await`), `cycle.stop` — по cycle id, принадлежащему folder. В мультипроектном потоке `cycle.listActive` не вводится (используется `cycle.status({})`), `cycle.follow` проверяет `folderId`, а фоновые `permission_id`/гранты привязываются к `(folderId, cycle)`.
3. Host-RPC `diagnostics.bundle` (`folder:"required"` для цикла или `app`-scope с `confirmation:"native"`, без записи в `workspace`) и `cycle.export` (`4 real` после `D4`, `folder:"required"`, `cycle` UUID, без записи в `workspace`) не допускают `folder:"optional"` с записью на диск.
4. Добавить `category` в `ContractError` и обрабатывать его в `bridge.ts:254`; поддержать `{workspace}` в `BuildContext` TS/Rust (строго из `assertBoundFolder`).
5. Одинаковое поведение в Electron и Tauri; общий `bridge-cases.json` с проверкой `category+code` и `code.search`.
6. Тест (`NOT RUN`): `test_desktop_bridge_protocol.py::test_granted_op_requires_folder`, `test_cycle_start_requires_grant`, `test_cycle_stop_wrong_folder`, `test_contract_error_preserves_category_and_code`, `test_code_search_workspace_placeholder`, `harness-app/tests/bridge.test.ts`.

**Gate:** нет пути, где grant-операция выполняется без folder/grant.

---

### B4. Renderer получает CLI path/stderr и может задавать owner password

**Дизайн-fix:** `core/SECURITY-FIX-DESIGN.md §3.B4`; статус плана `CLOSED-BY-PLAN`, код `OPEN`.

**Факты кода:**
- `harness-app/src/main/bridge.ts:51-58` — `appInfo()` возвращает `cli: this.opts.cli`; renderer показывает его (`renderer/core/LeftDock.tsx:28`).
- `harness-app/src/shared/ipc.ts:40,48` — `stderrTail` входит в `InvokeResult` и в событие `state`; `bridge.ts:234` отправляет его в renderer; renderer читает его (`renderer/studio/review.ts:27`).
- `shared/ipc.ts:62,123-127` — `auth.set` принимает пароль из renderer; `bridge.ts:65-68,145` хранит его в памяти и передаёт дочернему процессу как `HARNESS_OWNER_PASSWORD`; при этом `runner.ts:39` (`{ ...process.env }`), `runner.rs:99-103` и `bridge.ts:145`/`bridge.rs:265` передают `HARNESS_OWNER_PASSWORD` и весь `env` **всем** CLI-командам.
- `bridge-contract.json:122,256,688-806` — `--params-json {paramsJson}` (`parity.*`), `--settings-json` и `task.steer` `{text}` передаются через `argv` (`/proc/<pid>/cmdline`).
- `bridge.ts:102-107`/`bridge.rs:170-173` (`configFor`) пишут `<id>.toml` неатомарно (в Rust есть окно прав до `set_permissions(0o600)`), без `[server]` и **не фиксируют `folder_token`** при `folder.choose`/`cycle.grant` (поздний пересчёт не ловит symlink-подмену до `configFor`); `bridge.ts:138-139`/`bridge.rs:191` не проверяют `0600`/no-symlink для `keyFile`; `main/index.ts:29-35,61` пропускает любой `file://` URL в `will-navigate` (включая локальный HTML в проекте с доступом к `harnessDesktop`), не запрещает `will-attach-webview`, не проверяет `event.senderFrame` и не валидирует host/control-chars для `shell.openExternal`.
- `sync_transport.py:1476` (`unified_diff`), `cli.py:1213` (`sessions export -o`) + `chat_repl.py:98-115` (`export_session_markdown` без `redact`/atomic/secret-check), `loop.py:764-769` (`_brief` без `redact` и без обновления `label` после `PreToolUse.updated_input`), `loop.py:612-619` (`crash-*.txt` не `0600`), `safety.py:42-49` (не чистит PEM/URI-userinfo/literal password/`Authorization: Basic`/`Cookie`/JWT и расходится с `runner.rs:34-56`) допускают утечку секретов.
- Tauri: `src-tauri/src/ipc.rs:263-274`, `bridge.rs:112-119,264` — то же.

**Влияние:** renderer (и любой XSS/скомпрометированный UI-код) видит путь к CLI и хвост stderr, может подставить пароль владельца в дочерний процесс, а секреты окружения, `argv`, диффов, экспорта и crash-дампов утекают через `/proc`, неполный `redact` и неатомарные конфиги.

**Обязательное исправление:**
1. Убрать `cli` из `app.info` DTO, который видит renderer; путь — только в main/логах с redaction.
2. `stderrTail` — не пересекает IPC; UI получает типизированный `error.code/message` без сырого stderr.
3. Пароль — только через защищённый ввод main/OS keychain; renderer не передаёт `HARNESS_OWNER_PASSWORD`; дочерний CLI получает очищенный `env` (allowlist), а `HARNESS_OWNER_PASSWORD` — только серверным/auth операциям.
4. Перенести `paramsJson`/`settingsJson`/steer `text` из `argv` в `stdin`; писать `configFor` атомарно с `0600`; проверять `lstat`/`0600` для `keyFile` в обоих host; валидировать URL/host/control-chars в `setWindowOpenHandler`/`openExternal`.
5. Единый `redact` (PEM, JWT, `Authorization: Basic`, `Cookie`, URI-userinfo, `HARNESS_OWNER_PASSWORD`, literal password и вырезание абсолютных путей хоста; согласованный через `redaction-rules.json` между Python/TS/Rust) для `stderr`, `frames`, `text`, `unified_diff`, `export_session_markdown` (`chat_repl.py:98-115` + `cli.py:1213` с `secret_paths` deny, `O_NOFOLLOW` и `atomic_write` `0600` в ф.1 против `-o .env`/symlink) и `crash-*.txt` (`0600` atomic).
6. Host-only RPC `diagnostics.bundle` (`0.5 fake | 1..5 core (1, 3, 5)`, без имени `diagnostic.export`) и `cycle.export` (`0.5 fake | 4 real` после закрытия `D4`): сохранение только через native `showSaveDialog` в main/Rust host (или redacted clipboard для `cycle.export`) + `secret_paths`/VCS-deny/`O_NOFOLLOW` + `atomic_write` `0600`, без записи в `workspace`, без пути из renderer и без возврата сырого `stderr`/host-пути (включая `<session.dir>`) в renderer; `diagnostics.bundle` берёт только allowlist-срез `events.jsonl` (без `goal`/текстов, только если файл уже есть — не требуется в ф.1), а `cycle.export` экранирует Markdown/HTML-инъекции в `goal`/`findings[]`/`diff_summary`.
7. Тест (`NOT RUN`): `bridge.test.ts::app_info_has_no_cli_path`, `::diagnostic_bundle_redacted_no_cli_path`, `ipc-contract.test.ts::stderr_not_exposed`, `test_owner_password_never_from_renderer`, `harness/tests/test_diagnostic_bundle.py`, `harness/tests/test_cycle_export.py`, `harness/tests/test_redaction.py`.

**Gate:** в IPC-полезной нагрузке нет CLI path, stderr, env/секретов.

---

### B5. `stop` не убивает child и не даёт честный `aborted`

**Дизайн-fix:** `core/SECURITY-FIX-DESIGN.md §3.B5` (и `§4.N4`); статус плана `CLOSED-BY-PLAN` для phase-2 минимума, код `OPEN`; полный `stop(interrupt)` остаётся фазой 6.

**Факты кода:**
- `harness/src/harness/loop.py:457-470` — `should_stop` опрашивается на границе шага/перед моделью; текущий tool синхронный.
- `harness/src/harness/children.py:113-155` — `wait_children` запускает потоки и `join()`; отдельного cancel/kill child нет.
- `loop.py:468-470` — `_stopped()` даёт `stop_reason="stopped"`, `partial=True`; поля `aborted`/`effect` нет.
- `harness/src/harness/handoff.py:94-101` — `TerminalStatus` не содержит `waiting_user` (и по `PROTOCOL.md §6.1` `waiting_user` является **non-terminal** состоянием, поэтому в `TerminalStatus` не добавляется); `stopped` не различает graceful/interrupt.
- `children.py:72-79` — `max_children` считается по `_spawn_attempts` и не уменьшается после `wait_children`: это кумулятивный лимит, а сообщение говорит «одновременно».
- `harness-app/src-tauri/src/runner.rs:132-136,184-224` при таймауте убивает только прямой PID (не process group) и не отменяет `stderr_task`; Electron `detached:false` не создаёт pgid; `hooks.py:170` и `children.py:132-148` не изолируют и не прерывают дочерние процессы.

**Влияние:** `Стоп` оставляет child-потоки/процессы работать; итог не говорит, был ли шаг прерван и был ли эффект; UI может принять остановку за успех. `max_children` блокирует новые партии, хотя старые уже завершены.

**Обязательное исправление:**
1. `CancelToken`/`StopMode`; graceful — доработать tool, interrupt — прервать в объявленных точках; иначе `stop.deferred` (с отменой короткого `interrupt_grace_ms` в host).
2. `Report`/событие `stopped`: `aborted: bool`, `effect: none|applied|unknown`, `aborted_step`.
3. `ChildManager`: per-child stop и отмена ожидания; не оставлять daemon-потоки без учёта; на POSIX изолировать группы (`detached:true` + kill `-pgid` в Node, `process_group(0)` + `stderr_task.abort()` в Rust, `start_new_session=True` в `hooks.py`).
4. `max_children` — либо строго «одновременно» (уменьшать при завершении), либо переименовать в `max_spawn_total` и не обещать иное.
5. Тест: `test_stop_interrupt.py::test_stop_does_not_leave_child_running`, `test_aborted_is_not_passed`, `test_max_children_per_batch`.

**Gate:** после stop нет работающих child; `stopped aborted:false` ≠ `stopped aborted:true`; прерванный шаг не `passed`.

---

### B6. `permissionMode` — локализованная строка, а не enum

**Дизайн-fix:** `core/SECURITY-FIX-DESIGN.md §3.B6`; статус плана `CLOSED-BY-PLAN`, код `OPEN`.

**Факты кода:**
- `harness-app/src/renderer/studio.tsx:126` — `permissionMode: t("Local","Локально")`.
- `harness-app/src/renderer/workspace.tsx:93` — `useState("smart")`; другой экран/путь.
- `renderer/shell/Composer.tsx:60`, `settings/ModelsPolicySection.tsx:91` — строка показывается как есть.
- `renderer/studio.tsx` не содержит `read_only|ask|full`; `core/CLIENT-UX.md` требует selector, но контракта типа нет.
- `children.py:14` включает `browser_open`/`web_*` в `READ_ONLY`, а `loop.py:929-939` при `resume_task` берёт `role = cp.get("role", "lead")` (эскалирует при отсутствии поля) и не хранит `permission_mode`/`allowed_tools` в `checkpoint.json`.
- `memory_runtime.py:75-95` и `skills.py:138` вставляют записи в `<hidden_prompt>` внутри system-сообщения (`loop.py:234`) без экранирования `</hidden_prompt>`.

**Влияние:** UI не может безопасно передать режим в engine: «Локально»/«smart» — не `read-only|ask|full`; локализация меняет значение; mapping теряется; `read_only` оставляет сетевые инструменты, а `resume_task`/память/скиллы допускают эскалацию роли и prompt injection.

**Обязательное исправление:**
1. Тип `PermissionMode = "read_only" | "ask" | "full"` в shared contract; отображаемая строка — отдельно (`i18n`), не значение.
2. Mapping в engine: `read_only → careful + READ_ONLY_TOOLS = {"read","search_files","skill_view","code_search","wait_children"}` (без `write`/`spawn`/сети и с запретом MCP по `D29`); `ask → careful`; `full → ultra`; `never` отсутствует.
3. В `checkpoint.json` сохранять и валидировать при `resume_task` поля `role` (безопасный default `"researcher"`, не `"lead"`), `permission_mode`, `allowed_tools`.
4. Перенести память и скиллы в `<untrusted_content>` с экранированием закрывающих тегов.
5. Renderer передаёт enum; main валидирует; неизвестное значение — `invalid_request`.
6. Тест: `protocol-contract.test.ts::permission_mode_enum`, `test_permissions_matrix.py::test_ui_mode_mapping`, `test_resume_task_preserves_role_and_mode`.

**Gate:** в протоколе только enum; ни одна локализованная строка не управляет правами.

---

### B7. Tauri parity, close-checkpoint и license (контракт уже общий)

**Дизайн-fix:** `core/SECURITY-FIX-DESIGN.md §3.B7` (и `§4.N6`); статус плана `CLOSED-BY-PLAN` для foundation, код `OPEN`; полный lifecycle — фаза 5.

**Вердикт: подтверждён частично.** Факт «у Tauri нет общего контракта» **опровергнут**:
`harness-app/src-tauri/src/contract.rs:8` делает `include_str!("../../src/shared/bridge-contract.json")`.
Оба host читают один и тот же JSON. Реальные gap — не контракт, а parity-тесты, два ручных валидатора,
close-checkpoint, license/NOTICE и лишняя Tauri-поверхность (N6).

**Факты кода:**
- `harness-app/src-tauri/src/{bridge,ipc,runner,contract}.rs` — второй host с теми же операциями; `contract.rs` встраивает общий `bridge-contract.json`; grant-логика повторена (`bridge.rs:224-231`), `app_info` отдаёт `cli` (`bridge.rs:88-103`), пароль принимается (`ipc.rs:263-274`), `stderr_tail` уходит в событие (`bridge.rs:598`), но `runner.rs:38-60` его редактирует.
- `contract.ts` (`checkParam`, `ContractError` без `category`) и `contract.rs` (`check_param`) — **две реализации** правил над одним JSON; ошибки Electron проваливаются в `protocol/bridge_error`, `{workspace}` для `code.search` отсутствует в обоих `BuildContext`.
- `harness-app/src-tauri/Cargo.toml:1-9` — нет `license`; `harness-app/package.json` — `AGPL-3.0-or-later`, но файла `LICENSE` в `harness-app` нет (есть только `harness/LICENSE`, MIT).
- `src-tauri/src/lib.rs` — нет `on_window_event`/`RunEvent::ExitRequested`/close-checkpoint; Electron `main/index.ts:69-71` — `app.quit()` без `before-quit` и без завершения process group.
- `src-tauri/tauri.conf.json` — `withGlobalTauri: true`; `capabilities/default.json` — `core:default`, `dialog:default` (N6).
- `bridge-contract.json` — 34 операции, `cycle.*` нет; parity-тестов Electron↔Tauri нет; `src-tauri/tests` отсутствует.

**Влияние:** исправление только Electron оставляет дыру в Tauri; два валидатора расходятся по `category`/`code` ошибок; закрытие Tauri/Electron не сохраняет checkpoint и оставляет подпроцессы; `--detach`/SSH и owner password ведут себя по-разному.

**Обязательное исправление:**
1. Оставить общий `bridge-contract.json`; **не** дублировать правила вручную: генерировать/проверять `contract.ts` и `contract.rs` из одного описания (`contract-rules.json` + corpus `bridge-cases.json` с проверкой `category+code`, `ContractError.category` и `{workspace}` из `assertBoundFolder`).
2. Parity-тест: одинаковые op/params → одинаковые коды ошибок (`category+code`), grant, отсутствие argv/env/path; Rust integration + Electron fixture на одном наборе кейсов.
3. Close/quit в обоих host: единый shutdown budget (5 с), stop → checkpoint → kill `-pgid` (`SIGTERM→SIGKILL`) **до** `app.exit(0)` (с guard от повторного `CloseRequested`/`ExitRequested` в Tauri); тест закрытия.
4. `Cargo.toml` license + NOTICE; `LICENSE` для `harness-app` (AGPL) и `backend`.
5. Убрать `withGlobalTauri`/лишние capabilities (N6), поверхность renderer = Electron.
6. Тест: `test_desktop_bridge_protocol.py::test_electron_tauri_parity`; `src-tauri` integration `rpc_app_info_and_auth_and_rejects_unknown_fields` уже есть, нужны grant/error/close parity.

**Gate:** Electron и Tauri проходят один и тот же contract-test; закрытие обоих сохраняет checkpoint; license/NOTICE на месте; renderer-surface совпадает; два валидатора не расходятся.

---

## 2. Live-write gate (обязательный чек-лист)

Перед первой реальной записью в пользовательскую папку:

- [ ] B1 закрыт: unknown/`never` fail-closed, explicit mode.
- [ ] B2 закрыт: secret-path deny + atomic write + snapshot exclusions.
- [ ] B3 закрыт: grant без folder невозможен.
- [ ] B4 закрыт: нет cli/stderr/env в renderer.
- [ ] B5 закрыт: stop child + `aborted`/`effect`.
- [ ] B6 закрыт: permission enum.
- [ ] B7 закрыт: Tauri parity + close checkpoint.
- [ ] `snapshot`, `atomic-write`, `rollback`, `network-gate` из фазы 1 прошли тесты.
- [ ] Evidence: коммит, окружение, команда, `passed/failed/skipped`, лог.
- [ ] Feature flag `cycles=real` выключен по умолчанию до ручного включения.
- [ ] N1: единый secret-deny list во всех слоях (`SEC-08`).
- [ ] N2: запись в `.git`/CLI-конфиги запрещена без отдельного grant (`SEC-09`).
- [ ] N3: mutation-операции требуют main-side confirmation, не renderer-bool (`SEC-10`).
- [ ] N4: `stream.stop` реально убивает child (`SEC-11`).
- [ ] N5: SSRF/redirect/rebinding закрыты, network-gate default-deny (`SEC-12`).
- [ ] N6: поверхность Tauri не шире Electron (`SEC-13`).
- [ ] N7: `TurnCheckpointStore` не читает путь вне state root (`SEC-14`).

Любой неотмеченный пункт = live writes запрещены.

## 2.1. Новые security gaps N1–N7 (сводка)

Детали, факты кода и точные fix — `core/SECURITY-READINESS.md §8`; design-fix — `core/SECURITY-FIX-DESIGN.md §4`; work items — `core/IMPLEMENTATION-BACKLOG.md` (`SEC-08`…`SEC-14`). Статусы: код `OPEN`, план `CLOSED-BY-PLAN`; ни один не «реализован».

| ID | Гэп | Почему важен для B2 | Work item |
|---|---|---|---|
| N1 | Четыре несовпадающих списка секретов (`safety`/`tools`/`patch`/`guard.rs`/`dontdo`) | обход B2 через `id_ed25519`/`credentials.json`/`.pfx` | `SEC-08` |
| N2 | `LocalPort.write` может писать в `.git/` и `harness.toml`/CLI-конфиги | персистентность/эскалация за пределами цикла | `SEC-09` |
| N3 | Подтверждение мутаций только в renderer; `parity.* --yes`, policy/resource/task-операции без grant | обходит «владелец увидел эффект» | `SEC-10` |
| N4 | `stream.stop` — no-op, возвращает `true` | «Стоп» не останавливает CLI | `SEC-11` |
| N5 | SSRF/DNS-rebinding, редиректы не перепроверяются (`HttpModel._complete` на `model.py:82`), `skills_marketplace.py` без gate, traversal в `skills_kb.py`, `mcp.testConnection` без `network_gate`, Playwright service workers/WebRTC | сеть без разрешения и внутренние адреса | `SEC-12` |
| N6 | Tauri `withGlobalTauri:true` + широкие capabilities | поверхность renderer шире Electron | `SEC-13` |
| N7 | `TurnCheckpointStore.undo` доверяет manifest/blob | чтение/запись вне state root | `SEC-14` |

N1 обязан закрываться **вместе** с B2; N2/N4 входят в live-write gate; N3/N5/N6/N7 — до acceptance и parity. Дополнительно для N5 в офлайн-режиме (`1..5 core`): локальный provider endpoint разрешён только из `app-data` (`confirmation:"native"`, не из `harness.toml`/renderer), строго loopback-only с запретом HTTP-редиректов в `HttpModel`, изолированно от `network_gate`; `skills.search` отключён; `mcp.testConnection` требует `confirmation:"native"` + `network_gate` (`forbidden` при `network:"denied"`). Для `Active/Fallback` моделей (`model.py:207`, `config.py:30-31`) цена `0.0` трактуется как `Not tracked` (авто-fallback запрещён fail-closed).

## 3. Связанные блокеры (не security, но DoD)

- **Persistence/fake-core:** чат на `setTimeout` (`renderer/studio/conversations.ts:88-101`), `threads/pins/drafts` — `useState` (`:32-38`); reload теряет состояние; pinned/recovery DoD недостижим. Нужен durable store или честное «demo only».
- **Close:** Electron `app.quit()` (`main/index.ts:69-71`) без `before-quit`; Tauri без close-handler. Цикл не сохраняет checkpoint при закрытии.
- **Checkpoint durability:** `Session.write_checkpoint` атомарен (`session.py:92-100`), но cadence 10 шагов и per-write journal нет; `TurnCheckpointStore` не подключён.
- **Test manifest:** имена тестов в `core/ENGINE-PLAN.md` и `core/ACCEPTANCE-PLAN.md` расходятся; единый список — `PLAN.md §Test manifest`. `harness/tests/test_server_children_recovery.py:465-470` сейчас ждёт отказа для checkpoint v3 — при v3 тест нужно обновить (v3 принимается, неизвестная версия, например 9, отклоняется).
- **Лицензии/права:** `harness-app` и `backend` объявляют AGPL, но файлов LICENSE/COPYING нет; 38 серверных `roles/*.md` — права не подтверждены, только quarantine/reference; `roles/local/` нет; hoplite — без лицензии, только clean-room. См. `DECISIONS.md §5`.

## 4. Как фиксировать закрытие

1. Пункт получает `CLOSED` только с ссылкой на коммит и лог.
2. Тест должен проверять именно blocker, а не соседнюю подсистему.
3. Негативный кейс обязателен: обход не проходит.
4. Если исправление отложено — статус `OPEN`, не «partial security».
5. Никаких секретов/ключей/URL в evidence.

## 5. Итог

Семь пунктов §1 (B1–B7) и N1–N7 (§2.1) — **не рекомендации**, а условия допуска к live writes/acceptance. До их закрытия Sqwidix v0.0.2 может показывать fake-core UI и готовить документы, но не имеет права менять пользовательские файлы и выдавать цикл за безопасный. Ни один пункт не `CLOSED`: кода-фикса и лога нет. Полный fix, порядок и rollback — `core/SECURITY-FIX-DESIGN.md`; это `CLOSED-BY-PLAN`, не реализация и не открытие gate.
