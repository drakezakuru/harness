# Sqwidix v0.0.2 — IMPLEMENTATION BACKLOG

**Статус файла:** только план. Код и другие документы не менялись, тесты не запускались. Каждая работа ниже — `NOT STARTED`; каждый тест — `NOT RUN`. Других статусов в этом файле нет. Смена статуса возможна только с evidence по `core/ACCEPTANCE-PLAN.md §3.2`.

**Состав:** 74 implementation work items (60 базовых + 14 расширений Волн 6–11) + 5 приёмочных/доковых gate (`ACC-01`…`ACC-04`, `DOC-01`). Пять дублирующих ID объединены с родительскими без потери требований: `SEC-13` → `SEC-07`, `SAF-07` → `SEC-07` + `LIF-01`, `SID-06` → `SID-04`, `ENG-06` → `SEC-05`, `UI-06` → `UI-02`. Alias-таблица — §0.1.

**FINAL-AUDIT:** отдельного `FINAL-AUDIT.md` в `docs/sqwidix-v0.0.2` нет. Missing-fix список сверен по `SECURITY-BLOCKERS.md §2.1`, `core/SECURITY-READINESS.md §8`, `PROTOCOL.md §11–§13`, `SCOPE.md §1` и `client/CLIENT-ARCH.md §7.6`.

**Порядок владельца (CLI-first, 2026-12-01):** `DOC-01` → **CLI Phase 1** (Python safety `SEC-01/02/06/08/09/12/14`, `SAF-01..06`, `SAF-08`) → **Phase 2** (engine foundations) → **Phase 2.5** (local roles) → **Phase 3a** (CLI цикл + `harness sidecar`) → **Phase 3b** (Desktop host security `SEC-03/04/07/10/11` + `cycle.*` bridge `SID-04`) → **Phase 4** (GUI Sqwidix поверх рабочего sidecar + `reviewer`; `0.5 fake-core` UI-тесты не блокируют CLI `1–3a`) → **Phase 5** (lifecycle) → **Phase 6** (late v0.0.2: CLI → GUI) → **Phase 7** (acceptance/license). Поздние фазы v0.0.2 не вырезаются и не отправляются в v2.

**Почему такой порядок:** live writes запрещены до закрытия B1–B7 и safety-core; owner-функции доказываются в engine до process boundary; sidecar/bridge идёт до реального UI; роли до review/arbiter; lifecycle/global stop до идей и сервера; acceptance/license — последними.

**Внутренний порядок engine:** `core/ENGINE-PLAN.md §0` — `ENG-00` contracts/v3 → `SID-01` (F token/ledger) → `ENG-03` (C steer) → `ENG-05` (E write-hook) → `ENG-04` (D stop) → `ENG-02` (B stage) → `ENG-01` (A ask_user) → `SID-02` (G sidecar) → `SID-03`/`SID-04`/`SID-05`. Заголовки `ENG-*` сгруппированы по теме и не задают порядок; обязателен порядок F → C → E → D → B → A → G.

**Жёсткие инварианты:** один активный цикл на проект; единственный `checkpoint.json` — у `Session.write_checkpoint`; renderer не запускает процесс, не читает файлы и не строит argv; права только сужаются; `never` недостижим; серверная запись без approval-канала запрещена; нет успеха без terminal `finished partial:false`; локальная отправка не использует SSH/`task.run`/`--detach`; Tauri не считается parity-готовым без теста.

**Dependency spine:** `SEC-08` → `SEC-02` → `SEC-09`; `SEC-08` + `SAF-01` → `SAF-02` → `SAF-03`; `SEC-01` + `SAF-02` + `ENG-00` → `SEC-05` → `ENG-04` → `ENG-05`; `SEC-01` + `SEC-06` → `SAF-04` → `SAF-05` → `SEC-12`; `SAF-02` + `SAF-06` → `ENG-00` → `ENG-01`/`ENG-02`/`ENG-03`; `SAF-08` → `ENG-01`/`REV-02`; `SID-01` → `SID-02` → `SID-03` → `SID-04` (`SEC-03` + `SEC-07`) → `SID-05` → `SID-08`; `SID-01` + `SID-02` → `SID-07`; `SID-03` → `SID-09`; `UI-01` → `UI-02` → `UI-03`/`UI-04`/`ROL-05`; `SID-05` + `UI-02` → `UI-05` → `UI-03`; `ROL-01` → `ROL-02` → `ROL-03` → `ROL-04` → `REV-01`/`REV-02` → `REV-03`/`REV-04`; `ROL-03` + `SID-02` + `SEC-05` → `ROL-06`; `SID-05` + `SAF-06` + `ENG-04` + `SEC-07` → `LIF-01` → `LIF-02`/`LIF-03` → `LIF-04` → `LIF-05`; `LIF-01`/`LIF-02` → `LIF-06`; `ROL-03` + `LIF-03` + `ENG-04` → `LATE-01`; `SID-04` + `SID-08` + `SEC-01` + `SEC-10` + `SAF-01`/`SAF-02`/`SAF-04` + `ROL-03` + `REV-01` → `LATE-02`; `REV-02` + `ROL-04` → `LATE-03`; `SID-02` + `ROL-03` + consumer → `LATE-04`; фазы `0.5–5` → core `ACC-01` (`LATE-*` отдельно, не блокирует `0.5–5`) → `ACC-02`/`ACC-03`/`ACC-04` → `DOC-01` (final re-check; baseline — phase 0). `DOC-01` не блокирует `ACC-01`, иначе цикл.

**Порядок внутри security:** `SEC-08` (N1, единый список) идёт до `SEC-02` (B2); `SEC-09` (N2) после `SEC-02`; `SEC-03`/`SEC-04`/`SEC-06` — до `SEC-07`; `SEC-05` — foundation до `ENG-04`; `SEC-11`/`SEC-12` — до live-write gate.

**Forward-gate dependencies (честно, CLI-first):**
- **CLI Phase-1 safety gate (разрешает live writes в Python CLI):** закрывает `SEC-01`, `SEC-02`, `SEC-06`, `SEC-08`, `SEC-09`, `SEC-12`, `SEC-14`, `SAF-01`…`SAF-06`, `SAF-08`.
- **Desktop Phase-3b host gate (обязателен перед реальными циклами в GUI):** закрывает `SEC-03`, `SEC-04`, `SEC-07` (`N6` + `init-bridge` + `Cargo.toml` license), `SEC-10` (вкл. `Settings → Model`, `cycle.stopAll`/`roles.save`/`cycle.rollback`), `SEC-11` (`N4`) и `SID-04` (`cycle.*` в Electron/Tauri).
- **Pre-real-cycle gate (`cycles=real`):** дополнительно требует `SEC-05` (фаза 2 `stop-child`; `ENG-04` полный interrupt — фаза 6) и `LIF-01` (полный close UX — фаза 5). Поэтому security-поток идёт первым по исправлениям, но сквозные блокеры `B5`/`B7` окончательно закрываются вместе со связанными фазами.

**Live-write gate:** пока любой из `SEC-01`…`SEC-12`, `SEC-14` или `SAF-01`…`SAF-06` не прошёл gate, live writes в пользовательской папке запрещены; разрешены fake-core, temp-workspace и read-only проверки. Серверная запись запрещена до approval-канала (`SEC-01`, `LATE-02`).

---

## 0. Легенда и правила

| Поле | Значение |
|---|---|
| `ID` | стабильный идентификатор backlog; SEC = security, SAF = safety core, ENG = engine owner features, SID = sidecar/bridge, UI = client UI, ROL = roles/local, REV = review/arbiter, LIF = lifecycle, LATE = поздняя фаза v0.0.2, ACC = acceptance/license, DOC = docs consistency |
| `Status` | только `NOT STARTED` |
| `Tests` | только `NOT RUN`; имена — канон `PLAN.md §Test manifest` |
| `Gate` | условие, без которого следующий зависимый item не начинается |
| `Rollback` | как вернуть предыдущее поведение без потери данных |
| `Risk` | главный риск и что его сдерживает |

Правила:
1. Никакой item не начинается, пока не выполнены его `Dependencies` и gate зависимостей.
2. Никакой item не считается закрытым без кода, канонического теста, запущенного лога и отсутствия регрессий (JEV, server steer, handoff, SQLiteSession, server children).
3. `Rollback` не является разрешением на live writes: при откате live writes остаются выключены до повторного gate.
4. Любая поздняя функция (`LATE-*`) остаётся в v0.0.2; её отсутствие в UI/коде фиксируется как `NOT STARTED`, а не «v2».

### 0.1. Alias объединённых items

| Объединённый ID | Куда перенесено | Что сохранено |
|---|---|---|
| `SEC-13` (N6, Tauri surface) | `SEC-07` | `withGlobalTauri:false`, минимальные capabilities, `event.senderFrame`, parity-тест renderer-surface |
| `SAF-07` (Tauri close-checkpoint) | `SEC-07` + `LIF-01` | Tauri `ExitRequested` → stop → checkpoint → exit; parity с Electron; timeout → `crashed` |
| `SID-06` (Tauri cycle parity) | `SID-04` | те же `cycle.*`/ошибки/grant в Tauri; `test_electron_tauri_parity` |
| `ENG-06` (child limits/per-child stop) | `SEC-05` | `max_children` semantics, per-child cancel, `test_max_children_per_batch.py`, `test_stop_no_child_leak.py` |
| `UI-06` (fake global rail) | `UI-02` | `↻ N`, список циклов, fake `Стоп`/`Стоп всех`; реальная проводка — `LIF-05` |

### 0.2. Соответствие SCOPE-фазам (единственная matrix — `SCOPE.md §1`)

| Поток backlog | SCOPE phase | Примечание |
|---|---|---|
| `DOC-01` | 0 | baseline до кода; final re-check после `ACC-03` |
| `UI-01`, `UI-02`, `UI-04` | 0.5 | fake-core, включая fake question/stage/interrupt/global stop |
| `UI-08`…`UI-12` | 0.5 fake / 3–5 core (UI — 4, `target_write_seq` — 6) | расширения Волн 6–11: `cycle-presets`, `plan-before-edit`, `followup-queue` (`0.5` session-only по `D27(a)`, durable в ф.5), W10 UX (`Hunk-comments`, `Rewind Timeline`, `Turn Folding`, `Ctrl+K`, `Usage & Cost`), `Settings → {Skills, Hooks, MCP, Data}`, `EngineBadge` |
| `SEC-*`, `SAF-*` | 1 | safety foundation (включая `redaction-rules.json`, `SAF-08` `export_session_markdown`, raw-bytes `sha256` и `Settings → Model` в `SEC-10`); B5 final closure — 2/6; B3/B4/B7 bridge-часть — 1/3. Поздние `SKILL.md`/`MCP`/`VerificationRunner`/`diagnostics.bundle` не входят в Phase-1 gate |
| `SID-01`, `ENG-00`…`ENG-05` | 2 | engine foundations; `ENG-01`/`ENG-02`/`ENG-04`/`ENG-05` — 6 late |
| `ROL-01`…`ROL-04`, `ROL-07` | 2.5 (eval `7`) | локальные роли, registry, `route_roles` (`cap <= 4`) и Known-bug Eval Benchmark (`7` `live_eval`) |
| `ROL-05` | 0.5 fake / 4 real | `Settings → Subagents` (fake в 0.5, реальный `roles.save` в 4) |
| `ROL-06` | 3/4 | foreground `implementer` + subagent status (зависит от `SID-02`) |
| `SID-02`…`SID-11` | 3 (4 для `REV-01` инт.; 6 `interrupt`/`WriteHook`) | sidecar/bridge/protocol/truth table, `VerificationRunner` (`SID-10`), `ToolPassport` + планировщик + `ReadTracker` + `edit-actions` (`SID-11`) |
| `EXT-01`…`EXT-04` | 2.5 / 3–4 core (0.5 fake UI) | `SKILL.md` progressive (`EXT-01`), slash-команды (`EXT-02`), MCP safety (`EXT-03`), `Project Memory` (`EXT-04`) |
| `UI-03`, `UI-05`, `UI-07`, `REV-01`, `REV-02`, `REV-04` | 4 | real UI + reviewer |
| `LIF-01`…`LIF-08` | 5 (3–5 для `LIF-07`/`LIF-08`) | lifecycle, `budget-fuse` (`LIF-07`), `provider-resilience` + `diagnostics.bundle` (`LIF-08`); `LIF-05` — 6 late |
| `LATE-01`…`LATE-04`, `REV-03` | 6 | v0.0.2, поздняя фаза |
| `ACC-01`…`ACC-04` | 7 | acceptance/license/release |

Заголовки разделов («Поток SEC», «Поток SAF» и т.д.) — это потоки работ, а не номера фаз. Второй набор фаз запрещён; расхождение = дефект `DOC-01`.

### 0.3. Owner-requirements → items

| Требование владельца | Items |
|---|---|
| Один активный цикл на папку; разные папки параллельно; single instance | `LIF-04`, `SID-01`, `SID-05` |
| Живая папка; снимок до первой правки, включая незакоммиченное; `.harness` в `.gitignore` | `SAF-01`, `SAF-02`, `SAF-03` |
| Атомарная запись, hash, конфликт не затирает свежую правку | `SAF-02`, `SAF-03`, `SEC-14` |
| Режимы `read_only\|ask\|full`; `never` недостижим; права только сужаются | `SEC-01`, `SEC-06`, `SAF-04`, `ROL-03` |
| Сеть/установка/внешние действия — отдельное разрешение | `SAF-05`, `SEC-12` |
| `Стоп` graceful; interrupt честный; per-child stop или честный `unsupported` | `SEC-05`, `ENG-04`, `ROL-06` |
| Срок/«до стопа»; по сроку нет новых правок; непроверенное помечено; budget fuse (80% warning / 100% fuse) | `LIF-03`, `LIF-07` |
| Пресеты запуска, `Plan-before-Edit`, очередь follow-up | `UI-08`, `UI-09`, `UI-10` |
| `ToolPassport`, барьерный планировщик, каскад редактирования, `VerificationRunner` | `SID-10`, `SID-11` |
| Скиллы progressive, slash-команды, безопасный MCP, `Project Memory`, 12 хуков | `EXT-01`…`EXT-04`, `LIF-06` |
| Устойчивость провайдера, `diagnostics.bundle`, `cycle.export`, `route_roles` и W10 UI-расширения | `LIF-08`, `ROL-07`, `UI-11`, `UI-12` |
| Свёрнутое окно работает; полное закрытие = checkpoint/пауза; crash ≠ пауза | `LIF-01`, `LIF-02` |
| Сообщение применяется на safe boundary; смена цели не тихая | `ENG-03`, `UI-02` |
| Вопрос владельцу: очередь, `waiting_user`, независимая работа продолжается | `ENG-01` |
| Stage — группировка, не checkpoint/права/бюджет | `ENG-02` |
| Ревьюер — отдельный контекст; два разногласия → арбитр/пауза | `REV-01`, `REV-03` |
| Идеи — read-only, только после работы по цели, без auto-implementation | `LATE-01` |
| Сервер — opt-in, отдельное подтверждение, не обходит права/снимок/ревью | `LATE-02`, `SEC-01`, `SEC-10` |
| Локальная отправка — только `cycle.start`/sidecar, без SSH/`task.run`/`--detach` | `SID-08`, `SID-04` |
| Tauri parity, close-checkpoint, surface не шире Electron | `SEC-07`, `SID-04` |
| Секреты не в snapshot/логе/отчёте/модели; единый список | `SEC-08`, `SEC-02`, `SAF-08` |
| Локальные роли 6+4+служебные, registry во всех call sites, `max_turns` | `ROL-01`…`ROL-06` |
| Приёмка с evidence; skipped ≠ passed; поздние функции не выданы за готовые | `ACC-01`, `ACC-03`, `ACC-04`, `DOC-01` |

---

## 1. Поток SEC — security blockers B1–B7 и N1–N7 (SCOPE: фазы 1/3)

### SEC-01 — B1: approval fail-closed
- **Outcome:** `needs_confirmation` сначала проверяет hard floor (`danger`/`secret`), затем режим; неизвестный режим fail-closed; `never` недостижим из UI/пользовательского конфига; `run`/sidecar требуют явный `careful|ultra` (`--intake`/`--auto-mode` тем же контуром; `local run --mode` переименован в `--show-mode`); `PreToolUse` `updated_input` повторно прогоняет `actions.validate() → allowlist → hard floor → confirm → JEV` (либо запрещён); `hooks.py` fail-closed (`allow=False, decision="deny"`) с очищенным `env`, `start_new_session=True` и `sha256` trust-баннером для проектных хуков; серверный путь (`ServerToolPort`/`server_runtime`) не пишет без approval-канала — до отдельного решения D25 серверные записи запрещены.
- **Files:** `harness/src/harness/safety.py`, `harness/src/harness/loop.py`, `harness/src/harness/hooks.py`, `harness/src/harness/cli.py`, `harness/src/harness/server_runtime.py`, `harness/src/harness/server_tools.py`, `harness/tests/test_permissions_matrix.py`; UI-часть — `SEC-06`.
- **Dependencies:** нет.
- **Consumers/closure:** `SEC-06` (UI-enum) и `SAF-04` (полная матрица) потребляют результат позже; `SAF-04` — финальный gate матрицы, не prerequisite этого item.
- **Tests (NOT RUN):** `test_permissions_matrix.py::test_unknown_mode_fails_closed`, `::test_never_cannot_bypass_hard_floor`, `::test_run_requires_explicit_mode`, `::test_pre_tool_use_revalidates_hard_floor`, `::test_hook_failure_fails_closed`, `::test_server_write_requires_approval_channel`; `test_server_mode.py` (позже) не выдаёт серверную запись за разрешённую.
- **Gate:** без явного режима ни один mutating tool не выполняется; `never` отсутствует в UI/конфиге; `PreToolUse`/`hooks.py` не дают обхода; негативные обходы denied; JEV/approval-порядок не сломан; `run`/sidecar/server не имеют default `never` и не пишут при `allow_write=True` без approval.
- **Rollback:** вернуть прежний режимный набор только в non-live/test-контуре; live-write gate остаётся закрытым; feature flag `permissions_v2=false` не открывает запись; серверные записи остаются выключены.
- **Risk:** старые вызовы `smart/always` и default `never`; сломанный JEV/approval-порядок; обход через `PreToolUse.updated_input` или fail-open hook; скрытый обход через CLI; серверный `ServerToolPort` пишет при `allow_write=True` по умолчанию (D25).

### SEC-02 — B2: secret-path write deny
- **Outcome:** `LocalPort.write` запрещает `.env`, ключи, `id_rsa`/`id_ed25519`, `.npmrc`, `.netrc`, `.git-credentials`, `authorized_keys`, `.pfx` и остальные значения канонического списка `SEC-08` независимо от режима; `patch.apply_*` использует тот же список; `.env`/ключи не попадают в snapshot/лог. Atomic-helper и hashes — `SAF-02`; здесь проверяется, что все write/patch пути проходят через него, а не через `write_text`.
- **Files:** `harness/src/harness/tools.py`, `harness/src/harness/patch.py`, `harness/src/harness/safety.py`, snapshot-модуль (`SAF-01`), `harness/tests/test_atomic_write.py`, `harness/tests/test_secret_paths.py`, `test_secret_path_deny`.
- **Dependencies:** `SEC-08` (канонический список — обязательный prerequisite); `SAF-02` (atomic helper); `SAF-01` (исключения снимка); `SEC-01` — режимный контекст.
- **Tests (NOT RUN):** `test_atomic_write.py::test_secret_path_write_denied`, `::test_patch_atomic_write`, `::test_env_not_in_snapshot`; `test_secret_path_deny`; негативные `..`/symlink/hardlink/`.env.`/`.pfx`.
- **Gate:** запись в секретный путь невозможна ни одним tool; `.env` не появляется в snapshot/логе; patch secret-guard не ослаблен; все пути пишут через atomic helper; read-allowlist (`*.example`, `*.pub`, `public.pem`) только для чтения.
- **Rollback:** live writes выключены; deny-правило можно откатить только в dev-контуре, не в пользовательской папке; atomic helper не отключать в live.
- **Risk:** false positive на `.env.example`/шаблоны; symlink/relative-path обход; patch/manifest/undo пишут в обход `LocalPort`; расхождение с `SEC-08`.

### SEC-03 — B3: grant requires folder
- **Outcome:** операция с `grant` (или `workspace`/`ssh`) без `folderId` отклоняется `forbidden`/`invalid_request` до запуска CLI; запрет тихого `desktop.toml` fallback для мутирующих `desktop.resources.set`/`execution.policy.set`/`server.*`; `ContractError.category` передаётся через `bridge.ts:254` без потери `invalid_request`/`forbidden`; `{workspace}` поддержан в `BuildContext` TS/Rust для `code.search` строго из `assertBoundFolder`; `folder_token` фиксируется при `folder.choose`/`cycle.grant`; `cycle.start` требует grant `cycle` (folder+draft, TTL, one-shot, атомарное списание до `await`); `cycle.stop` — только cycle id, принадлежащий folder; `cycle.stopAll` не обходит folder/grant; Electron и Tauri ведут себя одинаково.
- **Files:** `harness-app/src/main/bridge.ts`, `harness-app/src-tauri/src/bridge.rs`, `harness-app/src/shared/bridge-contract.json`, `harness-app/src/shared/contract.ts`, `harness/tests/test_desktop_bridge_protocol.py`, `harness-app/tests/bridge.test.ts`, `bridge-parity.test.ts`.
- **Dependencies:** нет.
- **Consumers/closure:** `SID-04` (реальные `cycle.*`) и `SEC-07` (parity) зависят от этого item; полный grant-gate cycle закрывается на `SID-04`.
- **Tests (NOT RUN):** `test_desktop_bridge_protocol.py::test_granted_op_requires_folder`, `::test_cycle_start_requires_grant`, `::test_cycle_stop_wrong_folder`, `::test_cycle_stopall_requires_folder`; `bridge.test.ts::contract_error_preserves_category_and_code`, `::code_search_workspace_placeholder`; TS grant-replay tests.
- **Gate:** нет пути, где grant-операция выполняется без folder/grant; повторный commit — `grant_consumed`; чужой folder — `forbidden`; `cycle.stopAll` не принимает чужой/пустой scope; `ContractError.category` и `{workspace}` не ломаются; CLI не запускается.
- **Rollback:** `cycles=off`; старые preview/diff/apply grants не расширять; при сбое — запретить все cycle-операции.
- **Risk:** сломать существующие preview/diff/apply; Tauri отстаёт; grant replay/подмена draft; stopAll как обход folder-scope.

### SEC-04 — B4: no CLI/stderr/password in renderer
- **Outcome:** `app.info` не отдаёт `cli`; `stderrTail` не пересекает IPC; renderer не передаёт `HARNESS_OWNER_PASSWORD`; пароль — только main/OS keychain (передаётся только серверным/auth ops, не всем CLI); `paramsJson`/`settingsJson`/steer `text` перенесены из `argv` в `stdin`; `env_clear()` + allowlist в обоих runner; атомарная запись `0600` для `configFor` и `lstat/0600` для `keyFile`; ошибки — типизированный `error.code/message`; единый `redact` (PEM, URI-userinfo, literal password, `Authorization: Basic`, `Cookie`, JWT) до renderer, `unified_diff` (`sync_transport.py:1476`), `export_session_markdown` (`cli.py:1213`, `chat_repl.py:98-115`), `crash-*.txt` (`0600` atomic) и `AgentLoop._brief()` (`loop.py:764-769`); `main/index.ts` ограничивает `will-navigate` точным URL `dist/renderer/index.html`, запрещает `will-attach-webview`, проверяет `senderFrame` и валидирует `openExternal`; env ребёнка не логируется и не сериализуется в событие.
- **Files:** `harness-app/src/main/{bridge,runner,index}.ts`, `harness-app/src/shared/ipc.ts`, `harness-app/src/preload/index.ts` (поверхность не расширять), `harness-app/src/renderer/core/LeftDock.tsx`, `harness-app/src/renderer/studio/review.ts`, `harness-app/src-tauri/src/{ipc,bridge,runner}.rs`, `harness/src/harness/{safety,sync_transport,cli,loop}.py`, `tui/chat_repl.py`, tests.
- **Dependencies:** нет.
- **Consumers/closure:** `SEC-07` использует результат для Tauri parity; это следующий item, не prerequisite.
- **Tests (NOT RUN):** `bridge.test.ts::app_info_has_no_cli_path`, `ipc-contract.test.ts::stderr_not_exposed`, `test_owner_password_never_from_renderer`, `test_redaction.py`, event-scan на `HARNESS_OWNER_PASSWORD`/`PATH`/`cli`.
- **Gate:** в IPC-полезной нагрузке нет CLI path, stderr, env и секретов; renderer не может задать owner password; `paramsJson`/`settingsJson`/`steer.text` не в `/proc/<pid>/cmdline`; main-only логи/диффы/экспорт/crash-дампы редактируются; `auth.set` не создаёт env-переменную из renderer.
- **Rollback:** диагностику оставить в main-логах; никогда не возвращать CLI/stderr в renderer; `auth.set` только через защищённый ввод.
- **Risk:** сломать auth-flow; потеря диагностики; Tauri keychain/API отличаются; env утекает через stderr ребёнка.

### SEC-05 — B5: stop child + honest aborted + child limits (включает бывший ENG-06)
- **Outcome:** `CancelToken`/`StopMode`; per-child stop и отмена ожидания; `stopped` содержит `aborted`, `effect`, `aborted_step`; `max_children` — строго «одновременно» (уменьшать при завершении) либо переименован в `max_spawn_total`; после stop нет работающих child/daemon-потоков и process groups (`detached:true` + kill `-pgid` в Node, `process_group(0)` + `stderr_task.abort()` в Rust, `start_new_session=True` в `hooks.py`); `wait_children` не прячет очередь за параллельность; per-child stop, если не поддержан, возвращает `unsupported`, а UI не рисует кнопку.
- **Files:** `harness/src/harness/stop.py` (new), `harness/src/harness/children.py`, `harness/src/harness/loop.py`, `harness/src/harness/handoff.py`, `harness/src/harness/hooks.py`, `harness/tests/test_stop_interrupt.py`, `test_stop_no_child_leak.py`, `test_max_children_per_batch.py`, `test_cooperative_cancel.py`.
- **Dependencies:** `SEC-01`; `SAF-02` (безопасный interrupt записи); `ENG-00` (поля `aborted`/`effect` в checkpoint v3).
- **Closure:** B5 окончательно закрывается на `ENG-04` (полный interrupt); этот item не ждёт его.
- **Tests (NOT RUN):** `test_stop_interrupt.py::test_stop_does_not_leave_child_running`, `::test_aborted_is_not_passed`, `::test_stop_deferred_not_aborted`; `test_max_children_per_batch.py`; `test_stop_no_child_leak.py`; `test_cooperative_cancel.py`.
- **Gate:** после stop нет работающих child/pgid; `aborted:false` ≠ `aborted:true`; прерванный шаг не `passed`; `max_children` ведёт себя по имени; daemon-потоков нет; per-child stop честный (`unsupported` не выдаётся за успех). B5 окончательно закрывается только вместе с `ENG-04`.
- **Rollback:** `interrupt=false` (только graceful); `child_limits=false` — старое кумулятивное поведение с явной пометкой; per-child stop за флагом; вернуть старое имя лимита только с явной документацией.
- **Risk:** Python-поток нельзя убить; orphan-процессы; изменение семантики `max_children`; thread leak; flaky-тесты; per-child stop не поддержан.

### SEC-06 — B6: permission enum
- **Outcome:** `PermissionMode = "read_only" | "ask" | "full"` в shared contract; локализованная строка — только label, не значение; renderer передаёт enum; main валидирует; `never` отсутствует; неизвестное — `invalid_request`; `engine_approval` (`careful|ultra`) — отдельное поле, не UI-строка.
- **Files:** `harness-app/src/shared/ipc.ts`, `harness-app/src/shared/cycle.ts` (new), `harness-app/src/renderer/studio.tsx`, `workspace.tsx`, `renderer/shell/Composer.tsx`, `renderer/settings/ModelsPolicySection.tsx`, `harness-app/tests/protocol-contract.test.ts`, `harness/tests/test_permissions_matrix.py`.
- **Dependencies:** `SEC-01`.
- **Consumers/closure:** `SAF-04` потребляет enum позже; этот item не зависит от матрицы.
- **Tests (NOT RUN):** `protocol-contract.test.ts::permission_mode_enum`, `test_permissions_matrix.py::test_ui_mode_mapping`; UI selector tests; negative `never`/`smart`/localized string → `invalid_request`.
- **Gate:** в протоколе только enum; ни одна локализованная строка не управляет правами; mapping `read_only→careful + READ_ONLY_TOOLS` (`{"read","search_files","skill_view","code_search","wait_children"}` без `write`/`spawn`/сети/MCP до `D29`), `ask→careful`, `full→ultra`; `never` недостижим; persisted legacy-значения не становятся правами.
- **Rollback:** скрыть selector; engine всё равно требует явный `careful|ultra`; старые настройки игнорировать с явной ошибкой.
- **Risk:** persisted `smart/Local` в старых конфигах; i18n-регрессия; mapping не совпадает с allowlist; `engine_approval` подменяется renderer-строкой.

### SEC-07 — B7: Tauri parity foundation + close + surface (включает бывший SEC-13/SAF-07)
- **Outcome:** один shared contract (`bridge-contract.json` + `PROTOCOL.md`) для Electron/Tauri; `contract.ts` и `contract.rs` интерпретируют единый `contract-rules.json` (i64 и UTF-8 байты, `argv`/`workspace` optional в `contract.rs` для `kind:"host"`); parity-тест одинаковых op/params → одинаковых ошибок (`category+code`), grant, отсутствия argv/env/path; Tauri получает `CloseRequested` + `RunEvent::ExitRequested` (guard `shutting_down`) → stop → atomic write → checkpoint → kill `-pgid` (`SIGTERM→SIGKILL`) в едином **5000 мс** shutdown budget до `app.exit(0)` (полное close UX — `LIF-01`); `withGlobalTauri:false`, минимальные capabilities (`core:default` + `dialog:allow-open`), узкий `init-bridge` (`initialization_script` с `{ rpc, onEvent }` без `window.__TAURI__`), CSP (`script-src 'self'`, `connect-src 'none'`) + `on_navigation`, проверка `event.senderFrame`/window; `Cargo.toml` license-метаданные (текст — `ACC-02`).
- **Files:** `harness-app/src-tauri/src/{bridge,ipc,runner,contract,lib}.rs`, `harness-app/src-tauri/tauri.conf.json`, `harness-app/src-tauri/capabilities/default.json`, `harness-app/src-tauri/Cargo.toml`, `harness-app/src/shared/{bridge-contract,contract-rules}.json`, `harness-app/src-tauri/tests/parity.rs`, `harness-app/tests/bridge-parity.test.ts`, `harness/tests/test_desktop_bridge_protocol.py`, `src-tauri` integration tests.
- **Dependencies:** `SEC-03`, `SEC-04`, `SAF-06` (checkpoint для close).
- **Consumers/closure:** `SID-04` (cycle parity) и `LIF-01` (полный close UX) потребляют foundation позже; `SID-04` — отдельный gate.
- **Tests (NOT RUN):** `test_desktop_bridge_protocol.py::test_electron_tauri_parity`, `::test_tauri_renderer_surface_parity`, `::test_contract_validators_agree`; `bridge-parity.test.ts`; `src-tauri/tests/parity.rs`; Tauri integration close/auth/grant/error; surface только `rpc`/`onEvent`, нет глобального `__TAURI__`; close сохраняет checkpoint.
- **Gate:** оба host проходят один contract-test (`bridge-cases.json`); `contract.ts`/`contract.rs` не расходятся; grant/ошибки совпадают; renderer не получает argv/env/path; surface renderer одинаков в Electron и Tauri; закрытие Tauri сохраняет checkpoint; license-метаданные на месте.
- **Rollback:** Tauri host за флагом `tauri_host=false`; Electron-only с явным предупреждением, не выдавать за parity; global API не включать; `lifecycle_close=false`.
- **Risk:** Rust-реализация отстаёт; две кодовые ветки/валидатора; платформенные сигналы/закрытие; Tauri core API и capabilities; CI без Tauri.

### SEC-08 — N1: единый secret-deny list (идёт до B2)
- **Outcome:** один модуль (`harness/src/harness/secret_paths.py`; имя подтвердить) с каноническим списком: компоненты `.env`, `.npmrc`, `.netrc`, `.htpasswd`, `.git-credentials`, `credentials`, `secret`, `secrets`, `.git`; префиксы `.env.`, `id_rsa`, `id_ed25519`, `id_dsa`, `id_ecdsa`; суффиксы `.pem`, `.key`, `.p12`, `.pfx`, `.session`; имена `harness.env`, `harness-notify.env`, `github_pat`, `authorized_keys`, `known_hosts`, `credentials.json`, `secrets.yaml`. Read-allowlist только `.env.example/.env.sample/.env.template/.env.dist/*.pub/public.pem`. Список версионирован, импортируется в `tools` (`read`/`write`/`search_files`), `code_search.py` (`sniper_search`), `safety`, `patch`, `dontdo`, генерируется в Rust/TS; `LocalPort.read` (`tools.py:198-203`) при `ImportError` не глотает ошибку без `safety.redact`; `untrusted()` (`tools.py:43-45`) экранирует `</untrusted_content>`; `read`/`write`/`search`/`patch`/`snapshot` дают одинаковый deny.
- **Files:** `harness/src/harness/secret_paths.py` (new), `tools.py`, `code_search.py`, `safety.py`, `patch.py`, `dontdo/guards/harness_tools.py`, `harness-app/src-tauri/src/guard.rs`, shared contract/constants, `harness/tests/test_secret_paths.py`, `harness-app/tests/secret-paths.test.ts`.
- **Dependencies:** нет.
- **Consumers/closure:** `SEC-02`, `SEC-09`, `SAF-01`, `SAF-02`, `SAF-08` потребляют этот модуль позже; сам item от них не зависит.
- **Tests (NOT RUN):** `test_secret_paths.py::test_secret_list_parity_py_ts_rs`, `::test_matrix_all_layers`, `::test_read_credentials_json_denied`, `::test_write_id_ed25519_denied`, `::test_pfx_and_npmrc_denied`; негативные `..`/symlink/hardlink/`.env.`.
- **Gate:** ни один tool не читает/пишет/патчит секретный путь; списки совпадают во всех слоях; snapshot помечает исключения; `.env.example` читается, но не пишется; generated-константы не редактируются вручную.
- **Rollback:** deny не отключать в live-контуре; при сбое parity — live writes остаются выключены; старый список не восстанавливать.
- **Risk:** false positive на шаблоны; symlink/relative-path; drift Python↔TS↔Rust; «четыре списка» снова расходятся.

### SEC-09 — N2: `.git`/CLI-конфиги не пишутся
- **Outcome:** `LocalPort.write`/`patch` запрещают компоненты `.git`, `.harness` (кроме artifacts текущей сессии), `harness.toml` и CLI-конфиги; изменение требует отдельного grant; snapshot исключает `.git`; сообщение объясняет отказ; `package.json` scripts остаются доступны по дизайну.
- **Files:** `tools.py`, `patch.py`, `secret_paths.py`, `harness/tests/test_secret_paths.py`.
- **Dependencies:** `SEC-08`, `SEC-02`; `SAF-01` для snapshot-исключений.
- **Tests (NOT RUN):** `test_secret_paths.py::test_vcs_and_config_write_denied`, `::test_git_hooks_write_denied`, `::test_harness_toml_write_denied`, `::test_harness_session_artifacts_allowed`.
- **Gate:** без отдельного grant нельзя менять VCS-метаданные и конфиг CLI; snapshot не содержит `.git`; grant на конфиг не выдаётся по умолчанию.
- **Rollback:** live writes off; deny остаётся; отдельный grant не выдаётся по умолчанию.
- **Risk:** package.json scripts остаются доступны по дизайну; ложный deny на `.harness` session artifacts; обход через symlink/relative path.

### SEC-10 — N3: main-side confirmation для mutation
- **Outcome:** main выдаёт one-shot confirmation token/grant на каждую mutation-операцию; renderer получает challenge и не может подделать `confirmed`; `--yes` не является подтверждением; `parity.command`, `execution.policy.set`, `desktop.resources.set`, `Settings → Model` (`fallback_models[]`/локальный endpoint), `task.steer/cancel/cancelTree/pause/unpause`, `sync.download`, `cycle.stopAll`, `roles.save`, `cycle.rollback`, `mcp.testConnection`, `permission` decision без grant → `forbidden`.
- **Files:** `harness-app/src/main/bridge.ts`, `src/main/cycle/grants.ts`, `src/main/roles/*`, `src/shared/ipc.ts`, `src/shared/bridge-contract.json`, `harness-app/tests/bridge.test.ts`.
- **Dependencies:** `SEC-03`, `SEC-04`, `SEC-06`, `SID-04`.
- **Tests (NOT RUN):** `bridge.test.ts::mutation_requires_main_side_confirmation`, direct `invoke("parity.command")` → `forbidden`, policy/resource/cycle.stopAll/roles.save → `forbidden` без grant, `--yes` не принимается, grant replay → `grant_consumed`.
- **Gate:** ни одна mutation-операция не выполняется без main-side grant; renderer-bool не принимается; `roles.save` и `cycle.stopAll` не являются исключением; confirmation token не переиспользуется.
- **Rollback:** mutation ops скрыть/запретить; `cycles=off`; старые preview/diff/apply не ослаблять.
- **Risk:** сломать UX подтверждений; spoofing карточки; grant replay; mutation-операция забыта в списке.

### SEC-11 — N4: честный `stream.stop`
- **Outcome:** реестр процессов + `AbortController`/kill с grace (SIGTERM→SIGKILL); `stream.stop` возвращает `stopped|not_found`, а не `true`; после stop нет frames; `runner.ts`/`runner.rs` отменяют future; stop не убивает чужой PID.
- **Files:** `harness-app/src/main/bridge.ts`, `src/main/runner.ts`, `src-tauri/src/bridge.rs`, `src-tauri/src/runner.rs`, tests.
- **Dependencies:** `SEC-07` (parity, Tauri runner), `SEC-05` (kill/aborted semantics).
- **Scope:** stream.* не зависит от cycle sidecar; `SID-02` не prerequisite.
- **Tests (NOT RUN):** `test_desktop_bridge_protocol.py::test_stream_stop_kills_child`; bridge test: stop → no frames; not_found; Electron/Tauri stop parity; kill wrong PID → `forbidden`.
- **Gate:** stop ⇒ нет работающего child; результат честный; после stop нет frames; чужой процесс не убивается.
- **Rollback:** `stream.stop` не обещает kill; UI скрывает «Stop» до фикса; live writes off.
- **Risk:** SIGKILL/temp-файлы; дочерние процессы CLI; платформенные сигналы; race с timeout.

### SEC-12 — N5: SSRF/redirect/rebinding + network-gate
- **Outcome:** валидировать каждый redirect hop, подключаться к проверенному IP (custom opener/peer check), запрещать metadata/loopback/private/link-local на всех hops; `web_*`/`browser_*` — отдельное разрешение, default-deny; `skills_marketplace.py` через `network_gate` + `sha256` + запрет cross-origin + `atomic_write`; `skills_kb.py` (`O_NOFOLLOW`-containment + `<untrusted_content>`); Playwright `service_workers="block"`, отключение WebRTC/`ws://` к приватным адресам и честная фиксация границы IP-pinning без egress-прокси; scope разрешения (проект/сессия/разово) — owner-gate D14.
- **Files:** `tools.py`, `safety.py`, `config.py`, `skills_marketplace.py`, `skills_kb.py`, `harness/tests/test_network_gate.py`.
- **Dependencies:** `SAF-05`, `SEC-01`.
- **Tests (NOT RUN):** `test_network_gate.py`: redirect на `127.0.0.1` → deny; rebinding-стаб; `169.254.169.254` на первом и последнем hop; без gate — deny; новая цель после redirect проверяется заново.
- **Gate:** private/loopback/link-local/metadata недостижимы ни на одном hop; сеть требует явного разрешения; `web_*`/`browser_*` не входят в `read_only`.
- **Rollback:** `network_gate=false` = сеть в цикле выключена, не открыта; UI показывает «сеть запрещена».
- **Risk:** proxy/env; разрешённый egress может эксфильтровать данные в URL; DNS rebinding; TOCTOU между resolve и connect.

### SEC-14 — N7: `TurnCheckpointStore` containment
- **Outcome:** regex на `checkpoint_id`, `blob` только basename, containment check внутри state root, atomic undo; store подключён к каноническому snapshot/rollback цикла, а не только к TUI; `save()` при секретном пути помечает неполноту, а не падает.
- **Files:** `patch.py`, `snapshot/rollback` modules, `tui/chat_repl.py` (вызов), `harness/tests/test_rollback_path_traversal_rejected.py`.
- **Dependencies:** `SAF-01`, `SAF-02`, `SAF-03`, `SEC-08`.
- **Tests (NOT RUN):** `test_rollback_path_traversal_rejected`, `test_snapshot_wired_to_loop`, atomic undo; manifest tampering; `blob` с `../`/абсолютным путём; symlink.
- **Gate:** ни один путь вне state root не читается/пишется; snapshot интегрирован в loop; секретный путь не ломает весь undo; manifest не доверяется.
- **Rollback:** undo отключить; snapshot/rollback за флагом; live writes off.
- **Risk:** локальный злоумышленник с доступом к state dir; manifest tampering; симлинки; TOCTOU.

---

## 2. Поток SAF — atomic / snapshot / rollback и safety-core (SCOPE: фаза 1)

### SAF-01 — snapshot + manifest
- **Outcome:** снимок до первой правки, включая незакоммиченные изменения владельца; manifest с hash/size/mode; исключения по единому списку `SEC-08` (`.env`, ключи, `.git`, `node_modules`, кэши, symlink, ignored); `excluded:[...]`/`complete:false` вместо падения; лимит объёма; `.gitignore` для `.harness/`; список исключений виден; неполный откат честно помечен; точный список/лимит/retention — owner-gates D1–D3.
- **Files:** `harness/src/harness/snapshot.py` (new; имя модуля подтвердить при реализации), `.harness/cycles/<id>/manifest.json`, `harness/tests/test_cycle_snapshot.py`, `.gitignore`.
- **Dependencies:** `SEC-08` (secret exclusions). Снимок должен быть до первой записи; atomic helper — следующий item, не prerequisite.
- **Consumers/closure:** atomic/rollback items потребляют manifest позже; `SAF-01` не ждёт atomic helper.
- **Tests (NOT RUN):** `test_cycle_snapshot.py`; crash simulation; exclusions; volume-limit; retention policy; `.gitignore` содержит `.harness/`.
- **Gate:** снимок существует до первого write; manifest полный; секреты исключены; лимит/нехватка места обработаны явно; второго `checkpoint.json` нет; исключения видны UI/отчёту.
- **Rollback:** snapshot-модуль за флагом `snapshot=false`; старые `.harness/cycles` не читать без миграции; live writes остаются выключены.
- **Risk:** секреты в снимке; огромный объём; symlink/пути вне папки; ignored-файлы; нехватка места.

### SAF-02 — atomic write
- **Outcome:** пошаговое открытие от корня `workspace` через `dir_fd` (`O_NOFOLLOW | O_DIRECTORY`) с проверкой `st_nlink == 1` и `st_dev` (запрет `.resolve()` до `lstat`), `NFKC`-нормализация и запрет `:`/control-chars; temp (`O_EXCL`+`0600`) + `fsync` + `replace` + `fsync(dir)`; `expected_base_sha256`/`result_sha256` и хэширование **сырых байтов** (без `errors="replace"`/`\n`-нормализации в `LocalPort.read`/`ReadTracker`); `LocalPort.write`, `patch.apply_search_replace`, `patch.apply_unified_diff`, manifest, `SwarmNarrator.write_view_atomic` и undo атомарны; crash не оставляет полуфайлов/.tmp-мусора; единый deny `SEC-08` сохраняется; helper используется всеми write-путями, а не только `LocalPort`.
- **Files:** `harness/src/harness/tools.py`, `harness/src/harness/patch.py`, `harness/src/harness/atomic_write.py` (new; имя подтвердить), `harness/tests/test_atomic_write.py`.
- **Dependencies:** `SEC-08`; `SAF-01`.
- **Tests (NOT RUN):** `test_atomic_write.py`; crash на temp/fsync/rename; patch atomic; hash до/после; cleanup; `.env` deny через atomic path.
- **Gate:** после падения нет полуфайлов; старый или новый файл цел; hash корректен; `.env` не пишется; temp не остаётся; `patch`/manifest/undo не используют `write_text`.
- **Rollback:** `atomic_write=false` возвращает старое поведение только в non-live контуре; live writes запрещены.
- **Risk:** производительность/fsync; Windows rename; память на больших patch; обход через прямой `LocalPort.write`/manifest/undo.

### SAF-03 — conflict-safe rollback
- **Outcome:** откат только при `current hash == result hash`; `current == base` — no-op; иначе 3-way conflict; созданные/удалённые файлы; свежая правка владельца не затирается.
- **Files:** `harness/src/harness/rollback.py` (new; имя подтвердить), snapshot/atomic modules, `harness/tests/test_cycle_rollback_conflicts.py`.
- **Dependencies:** `SAF-01`, `SAF-02`.
- **Tests (NOT RUN):** `test_cycle_rollback_conflicts.py`; created/deleted; third-party conflict; symlink/outside.
- **Gate:** все conflict-сценарии не теряют данные; свежая правка защищена; откат не выдаёт себя за успех при конфликте.
- **Rollback:** rollback-UI за флагом `rollback=false`; ручное восстановление из snapshot; live writes выключены.
- **Risk:** line-ending/hash mismatch; created/deleted edge cases; symlink; ложный conflict.

### SAF-04 — permission mapping + matrix
- **Outcome:** engine mapping `read_only→careful + allowlist без write/spawn`, `ask→careful`, `full→ultra`; `never`/unknown fail-closed; `run` требует явный режим; matrix «режим × действие × JEV × hook»; права роли — только пересечение; `read_only` — жёсткий пол.
- **Files:** `harness/src/harness/safety.py`, `loop.py`, `cli.py`, `children.py`, `harness/tests/test_permissions_matrix.py`.
- **Dependencies:** `SEC-01`, `SEC-06`.
- **Tests (NOT RUN):** `test_permissions_matrix.py` (весь набор); `test_ui_mode_mapping`; `test_read_only_cannot_write`; JEV on/off; hook allow/block.
- **Gate:** read-only не пишет/не spawn/не сеть; ask спрашивает mutating; full не обходит hard floor; unknown/never fail-closed; матрица подтверждена логом.
- **Rollback:** `permissions_v2=false` только для non-live; live writes остаются запрещены; UI скрывает selector.
- **Risk:** legacy-режимы; JEV стоит после confirm; role allowlist шире режима; скрытый `never` в конфиге.

### SAF-05 — network-gate
- **Outcome:** `web_search`/`web_fetch`/`browser_*` — отдельное разрешение, не read-only; `_public_http` — второй барьер; default deny; UI/роль показывают «сеть запрещена»; до gate сетевые действия в цикле выключены.
- **Files:** `harness/src/harness/safety.py`, `tools.py`, `loop.py`, `config.py`, `harness/tests/test_network_gate.py`.
- **Dependencies:** `SAF-04`.
- **Tests (NOT RUN):** `test_network_gate.py`; default-deny; JEV/hook не обходят; no-network guard.
- **Gate:** сеть не проходит без gate; default deny; `_public_http` не единственный барьер; роли без gate не имеют сети.
- **Rollback:** `network_gate=false` означает «сеть в цикле выключена», а не «открыта»; UI это показывает.
- **Risk:** сломать существующие web-tools; proxy/env; private-address обход; тесты без сети.

### SAF-06 — checkpoint-basic
- **Outcome:** `Session.write_checkpoint` (`O_EXCL`+`fsync(dir)`) cadence 10 + finish/steer; сохранять и валидировать `role` (безопасный default `"researcher"`, не `"lead"`), `permission_mode`, `allowed_tools` для `resume_task`; единственный checkpoint в session-dir; graceful close UX — `LIF-01`; после crash потеря до 9 шагов честно показывается.
- **Files:** `harness/src/harness/session.py`, `loop.py`, `config.py`, `harness/tests/test_resume.py`, `test_sidecar_lifecycle.py` (позже).
- **Dependencies:** `SAF-02`.
- **Tests (NOT RUN):** `test_resume.py`; atomic checkpoint; cadence; crash recovery; path ownership.
- **Gate:** checkpoint durable; путь `<session.dir>/<session>/checkpoint.json`; `.harness/cycles/<id>/checkpoint.json` отсутствует; resume работает.
- **Rollback:** `checkpoint_every`/flag; старые v1/v2 читаются; live writes не включать.
- **Risk:** размер checkpoint; потеря шагов; соблазн второго checkpoint; fsync-сбой.

### SAF-08 — redaction / secret log scan + `redaction-rules.json`
- **Outcome:** единый версионированный файл правил `redaction-rules.json` (shared parity Python/TS); секреты вырезаются до лога/checkpoint/отчёта/экспорта/`export_session_markdown` (`0600`+`O_NOFOLLOW`)/модели; snapshot exclusion виден; evidence не содержит секретов; exception traces не раскрывают ключи; redaction — страховка, не гарантия «агент не видел секрет».
- **Files:** `harness/src/harness/safety.py`, `session.py`, `cli.py`/`chat_repl.py`, `redaction-rules.json` (new), audit/log path, `harness/tests/test_redaction.py`.
- **Dependencies:** `SAF-01`, `SAF-02`, `SEC-08`.
- **Tests (NOT RUN):** `test_redaction.py`; log/checkpoint/report/export scan; `.env`/key exclusion; exception trace; base64/embedded token cases.
- **Gate:** лог/отчёт/экспорт без секретов; evidence без секретов; redaction до отправки модели; snapshot exclusion виден.
- **Rollback:** отключить экспорт; логи только main; live writes off.
- **Risk:** false positive; секреты в traceback; prompt injection; redaction обходится через base64/кодировку.

---

## 3. Поток ENG — ask_user / stage / steer / stop и engine prerequisites (SCOPE: фазы 2/6)

### ENG-00 — checkpoint v3 contract
- **Outcome:** `CHECKPOINT_VERSION=3`, `READABLE_VERSIONS=(1,2,3)`; поля `role`, `permission_mode`, `allowed_tools` (безопасный fallback при отсутствии в старых v1/v2 — `"researcher"`, не `"lead"`), `stage`, `stages`, `pending_questions`, `write_seq`, `last_checkpoint_reason` (`step|finish|steer|write_before|write_after|close|resume`), `aborted`, `abort_effect`, `aborted_step`; старые v1/v2 читаются; `test_server_children_recovery.py` обновлён: v3 принимается, v9 отклоняется; `waiting_user` является **non-terminal** состоянием (`PROTOCOL.md §6.1`) и в `TerminalStatus` **не** добавляется (второго checkpoint нет).
- **Files:** `harness/src/harness/session.py`, `loop.py`, `handoff.py`, `harness/tests/test_resume.py`, `test_server_children_recovery.py`.
- **Dependencies:** `SAF-06`.
- **Tests (NOT RUN):** `test_resume.py` v1/v2/v3 round-trip + `test_resume_task_preserves_role_and_mode`; `test_server_children_recovery.py` (update); unknown version rejected; `last_checkpoint_reason` enum.
- **Gate:** v3 round-trip; v1/v2 читаются; неизвестная версия отклоняется; второго checkpoint нет; старый тест обновлён явно, не удалён; `waiting_user` не становится terminal и не добавляется в `TerminalStatus`.
- **Rollback:** писать v2 при `checkpoint_v3=false`; v3-файлы читаются, но поля игнорируются; live writes off.
- **Risk:** старые клиенты; тест v3; раздувание checkpoint; миграция; смешение `waiting_user` с terminal handoff.

### ENG-01 — ask_user
- **Outcome:** действие `ask_user` в `ACTIONS`; `QuestionStore` + `questions.jsonl` (append-only, atomic/fsync); `waiting_user`; очередь и `pending_questions`; ответ `option_id|text` ровно один; root-only; `can_ask_user:false` у критиков/клиентов/ревьюеров; safe boundary; close/resume; redaction; `jev_ask`/`confirm` не смешиваются.
- **Files:** `harness/src/harness/actions.py`, `harness/src/harness/questions.py` (new), `loop.py`, `children.py`, `safety.py`, `session.py`, `cli.py`, `sidecar.py` (later), `harness/tests/test_ask_user_contract.py`, `test_ask_user_queue.py`.
- **Dependencies:** `ENG-00` (pending_questions/checkpoint); `SAF-08` (redaction).
- **Integration/consumers:** `SID-02` — integration gate для реального канала; engine-тесты идут на fake broker без ожидания sidecar. `SEC-04` — host redaction, не prerequisite engine.
- **Tests (NOT RUN):** `test_ask_user_contract.py`, `test_ask_user_queue.py`; JEV-различие; critic deny; close/resume; secret redaction; headless no deadlock.
- **Gate:** схема/id уникальность; модель не вызывается до ответа; ответ идемпотентен; критик не задаёт вопрос; close/resume не теряет; вопрос не обходит права/approval; `waiting_user` не terminal; уже запущенные независимые дети продолжаются, новые независимые проверки не стартуют.
- **Rollback:** `ask_user=false`; headless возвращает observation «канал недоступен», не deadlock; UI скрывает карточку; v3-файлы читаются.
- **Risk:** deadlock без broker; дубликат на resume; смешение с `jev_ask`/`confirm`; блокировка единственного loop-потока; `question` выдан за permission.

### ENG-02 — stage
- **Outcome:** `stage_start`/`stage_finish` (имена — owner-gate D16); `StageTracker` (`start/finish/current/history/restore`); `stage.started/finished`; step/event привязка `stage_id`; checkpoint v3; resume со stage N; root-only; пустой план — implicit `main`; stage — группировка, не checkpoint/права/бюджет; `total:null` не рисует `/M`.
- **Files:** `harness/src/harness/actions.py`, `harness/src/harness/stages.py` (new), `loop.py`, `session.py`, `harness/tests/test_stage_events.py`, `test_resume.py`.
- **Dependencies:** `ENG-00`.
- **Tests (NOT RUN):** `test_stage_events.py`; start/finish/idempotency; v1/v2/v3; resume N; child cannot stage; no phantom stage; empty plan → `main`.
- **Gate:** ровно один активный; index/id стабильны; resume не сбрасывает step; stage не меняет права/бюджет; UI не выдумывает этапы; stage не создаёт второй checkpoint.
- **Rollback:** `stage=false`; stage-поля не пишутся; UI показывает только шаг N; v3 читается без stage.
- **Risk:** модель плодит пустые stage; checkpoint растёт; UI рисует фантом; stage путают с checkpoint; неверное имя действия (D16).

### ENG-03 — steer queue
- **Outcome:** `LocalSteerTransport`/`SteerStore` с durable `steer.jsonl`; дедуп по `override_id`; fetch только неприменённые; ACK после checkpoint; применение только на safe boundary (не вызывать `_apply_steers` при `final=True` и при активном `_stop_requested()`, откат памяти при сбое `_checkpoint()`); лимит очереди 32 (`steer_queue_full`); `goal` — только явный `kind="goal"`; другая задача — `Отложить`/`Сменить цель`, без тихой смены; root-only; события `steer.accepted/applied`; `status.pending_steers`.
- **Files:** `harness/src/harness/steer.py` (new), `loop.py`, `safety.py`, `tui/chat_repl.py`, `sidecar.py` (later), `harness/tests/test_steer_queue.py`, `test_sidecar_steer.py`.
- **Dependencies:** `ENG-00`, `SAF-06`.
- **Tests (NOT RUN):** `test_steer_queue.py`; slow write не прерывается; duplicate id; ACK crash; stop/resume; goal explicit; server steer regression; steer во время `waiting_user` не обрывает вопрос.
- **Gate:** steer не внутри tool и не рвёт atomic write; duplicate/ACK crash безопасны; `goal` не меняется тихо; серверный steer зелёный; очередь переживает kill -9.
- **Rollback:** `steer=false`; серверный steer не трогать; `steer.jsonl` остаётся читаемым, но не используется.
- **Risk:** потеря очереди при kill -9; тихая смена цели; steer во время `waiting_user`; дубликат после resume.

### ENG-04 — graceful stop / interrupt
- **Outcome:** `CancelToken`/`StopMode`; graceful завершает tool и checkpoint; interrupt отменяет новые model calls, помечает текущий tool `aborted`; `stop.deferred` для non-interruptible с отменой короткого `2000 мс` `interrupt_grace_ms` в host (переход на graceful-budget, без ложного `SIGKILL`); `effect: none|applied|unknown`; `step.aborted`, не `step_done`; SIGINT/SIGTERM; exit `1` для `stopped` (при сохранении `EXIT_INTERRUPTED=130` для Ctrl-C); per-child cancel использует `SEC-05` foundation (`detached:true`/kill `-pgid` до exit).
- **Files:** `harness/src/harness/stop.py` (new), `loop.py`, `tools.py`, `port.py`, `cli.py`, `handoff.py`, `sidecar.py` (later), `harness/tests/test_stop_interrupt.py`, `test_cooperative_cancel.py`, `test_handoff.py`.
- **Dependencies:** `SAF-02`, `ENG-00`, `SEC-05`.
- **Tests (NOT RUN):** `test_stop_interrupt.py`; graceful slow tool; interrupt during model/tool; write effect none/applied/unknown; stop.deferred; SIGINT/SIGTERM/SIGKILL; no `step_done` for aborted; idempotent second stop.
- **Gate:** graceful всегда checkpoint; interrupt честный; нет полуфайла; aborted не success; повторный stop идемпотентен; resume работает; `stop.deferred` не выдаётся за `aborted`.
- **Rollback:** `interrupt=false`; UI показывает только graceful; `stop.deferred` остаётся честным; live writes off.
- **Risk:** синхронный C/HTTP не прерывается; `KeyboardInterrupt` портит состояние; платформенные сигналы; orphan child; `effect:unknown` выдан за success.

### ENG-05 — checkpoint per write / write journal
- **Outcome:** `WriteHook.before/after` + `WriteJournal` `writes.jsonl`; root checkpoint `write_before`/`write_after` (при сбое `before` или `write_before` checkpoint запись **отменяется**, fail-closed); `expected_base_sha256` и `expected_result_sha256`; сверка `checkpoint.write_seq < writes_last_seq` при `resume` и честное предупреждение при unresolved intent; `_checkpoint()` в `finally` `wait_children`; wire-событие `checkpoint` без `write_seq` и без абсолютного пути хоста; не второй checkpoint; подключение `patch.apply_*` к `WriteHook` выполняется после включения `patch`-действий в `ACTIONS` + `safety.py` + `READ_ONLY_TOOLS` (либо через единый write-port).
- **Files:** `harness/src/harness/write_hook.py` (new), `loop.py`, `session.py`, `patch.py`, `config.py`, `harness/tests/test_checkpoint_on_write.py`, `test_resume.py`.
- **Dependencies:** `SAF-02`, `ENG-00`, `ENG-04`.
- **Tests (NOT RUN):** `test_checkpoint_on_write.py`; before/after once; crash intent; child write; `checkpoint_on_write=false`; no second checkpoint; patch/manifest write journaled.
- **Gate:** после каждого root write есть checkpoint до/после; journal durable; resume честно предупреждает; checkpoint не ломает cadence/finish/steer/server children; `write_seq` монотонен.
- **Rollback:** `checkpoint_on_write=false` → cadence 10; честно называть «coalesced», не per-write; journal остаётся читаемым.
- **Risk:** latency/размер; обход через `port_factory`/прямой `LocalPort.write`; fsync-сбой; patch вне gate; child writes вне root checkpoint.

---

## 4. Поток SID — sidecar / bridge и protocol (SCOPE: фазы 2/3)

### SID-01 — cycle token + event ledger
- **Outcome:** `CycleToken` (`cycle_id/session_id/project_root/folder_token/pid/start_time/heartbeat_at/status/owner_nonce`), единая блокировка на постоянном `active.lock` per-`folder_token` (без `unlink`), `CycleRegistry.claim/heartbeat/release/recover_stale` (stale определяется по `flock` + `(pid, start_time, owner_nonce)`, не по паузе `heartbeat > 30с`); один активный цикл на проект; единый межпапочный индекс `<session.dir>/active-cycles.json` (с постоянным `active-cycles.lock` + `atomic_write`, без второго `<appData>/cycles.json`); `EventLedger` `events.jsonl` с `seq`/`event_id`/cursors и восстановлением оборванного хвоста без `\n`; `run_task`/`resume_task` вызывают `CycleRegistry.claim()` строго **до** `HandoffStore.claim()` (lock order `CycleRegistry → HandoffStore`) и `release()`; в `read_only` файлы цикла выносятся в `<session.dir>/cycles/<folder_token>/<cycle_id>/`; stale после kill -9 — `abandoned/recovered`, живой не отбирается.
- **Files:** `harness/src/harness/cycle.py` (new), `loop.py`, `cli.py`, `.harness/cycles/<cycle_id>/{token.json,events.jsonl}` (в `read_only` — `<session.dir>/cycles/<folder_token>/<cycle_id>/`), `harness/tests/test_cycle_registry.py`, `test_event_ledger.py`.
- **Dependencies:** `SAF-06`, `ENG-00`.
- **Tests (NOT RUN):** `test_cycle_registry.py`; `test_event_ledger.py`; kill -9; replay (вкл. битый хвост); cursor; two starts; lock order.
- **Gate:** два старта → conflict; живой токен не отбирается; replay без потерь/дублей; terminal записан до stdout; нет второго checkpoint.
- **Rollback:** `cycle_ledger=false`; live writes off; старые `.harness/cycles` не читать без миграции.
- **Risk:** PID reuse; NFS/Windows lock; инверсия локов; ledger растёт; `.harness/` не в `.gitignore`.

### SID-02 — sidecar process
- **Outcome:** единый долгоживущий `harness sidecar --json --config ...` (duplex JSONL stdin/stdout под host-супервизором, без `commands.jsonl` spool и без `--detach`; лимит кадра ≤ 64 KiB); транспортный handshake `ready` (вне `EventEnvelope` и вне `seq >= 1` цикла)/capabilities (`ask_user|stage|steer|interrupt|permission|follow`, без `stop_all`); команды `start/steer/stop/status/answer/permission/shutdown` + `plan.approve`/`limits.update`; при `plan_before_edit` принудительный `READ_ONLY_TOOLS` до `plan.approve` (`state=="waiting_plan" && permission!="read_only"` + сброс pre-plan `ReadTracker`) и `steer` из `waiting_plan` в `running`; worker thread; stdout только протокол; `repeated-failure-guard` (`test_repeated_failure.py`); EOF/SIGTERM → graceful stop + checkpoint (`exit 1` для `stopped`); SIGKILL → последний checkpoint; неизвестная команда не валит процесс; `confirm`/`ask_user` не блокируют reader и `waiting_user` не блокируется `wait_children`.
- **Files:** `harness/src/harness/sidecar.py` (new), `harness/src/harness/cycle_protocol.py` (new), `cli.py`, `config.py`, `harness/tests/test_sidecar_protocol.py`, `test_sidecar_steer.py`, `test_repeated_failure.py`, `test_plan_before_edit_readonly.py`.
- **Dependencies:** `SID-01`.
- **Integration:** полный набор событий `ENG-01`…`ENG-05` — integration gate, не prerequisite запуска sidecar; ранний срез — graceful + steer/stop/status + `plan-before-edit` + `repeated-failure-guard`.
- **Tests (NOT RUN):** `test_sidecar_protocol.py`, `::test_stop_graceful_checkpoint`; `test_sidecar_steer.py`; `test_repeated_failure.py`; `test_plan_before_edit_readonly.py`; unknown command; ACK/error; stdin EOF/SIGTERM/SIGKILL; status; stdout parse.
- **Gate:** sidecar запускает/возобновляет; все команды ack; stdin EOF/SIGTERM checkpoint; SIGKILL честный; stage/question не выдумываются до работ; stdout не содержит логов.
- **Rollback:** `sidecar=false`; CLI one-shot; `cycles=off`; UI не показывает кнопку.
- **Risk:** stdout contamination; `confirm`/`ask_user` блокирует reader; signals; дрейф handshake `ready` и `seq`.

### SID-03 — protocol contract (golden corpus)
- **Outcome:** golden corpus `harness-app/tests/fixtures/protocol/*.jsonl` (`commands`, `events`, `invalid`, `answers`, `aliases`); Python `test_protocol_contract.py`; TS `protocol-contract.test.ts`; envelope, `seq`, `event_id`, `question/options` (2–4 объекта, `default` — id, `answer` ровно `option_id|text`), `stopped` с `aborted/effect`, `stage total:null`/status→UI label, permission enum, reason enums, unknown field; расширение `PROTOCOL.md` до старта фазы 3: `plan.ready`/`plan.approve`/`waiting_plan`/`waiting_on:"plan"`, `budget.warning`/`limits.update`/`usage`, `verification_policy`/`evidence[]`/`not_checked[]`/`verification_failed` в `finished`, `provider.*`/`models_used[]` (в `finished`/`stopped`/`cycle.status`), `findings.triage` (ф.4), `arbiter.*`/`target_write_seq` (ф.6); canonical names (`event`, `cycle`, `question_id`, `option_id`, `aborted`) и запрет `cycleId/questionId/optionIndex/interrupted` в output; aliases (`type`, `cycleId`, `questionId`, `optionIndex`, `interrupted`) только на входе host.
- **Files:** fixtures, `harness/tests/test_protocol_contract.py`, `harness-app/tests/protocol-contract.test.ts`, `harness-app/src/main/cycle/normalizer.ts`.
- **Dependencies:** `SID-02`, канон `PROTOCOL.md §11–§12`.
- **Tests (NOT RUN):** оба contract-теста; `aliases.jsonl`; duplicate seq/gap; `event_id` dedup; `stopped` missing `aborted/effect`; unknown field; `permission` decision enum; `never` отклоняется; options/default/answer; stage `total:null`/status; terminal truth corpus; local send corpus.
- **Gate:** Python и TS читают один corpus; renderer видит только канон; aliases нормализуются; unknown field — error; corpus не устарел; output не содержит alias-полей; `default` не отправляется сам; `answer` не содержит оба поля.
- **Rollback:** protocol v1 freeze; `sidecar=false`; renderer не получает raw stdout.
- **Risk:** docs drift; aliases протекают; corpus фиксирует баг; cross-language расхождение; reason enum не валидируется.

### SID-04 — cycle.* bridge + grant + Tauri parity (включает бывший SID-06)
- **Outcome:** `cycle.grant/start/steer/stop/status/follow/answer/permission/stopAll` + `cycle.diff`/`cycle.rollbackPreview`/`cycle.rollback` (`Safe/Unsafe/Ignored` 3-way, проверка `paths` и ключей `resolutions` через `safeRelPath` + `secret_paths`/VCS-deny, `folder:"required"`, `mutation:true` + confirmation/grant для `cycle.rollback`, запрет при активном/waiting цикле); фиксированный argv для `harness sidecar --json --config {config}` (`{cycle}` только в `BuildContext`/`start`, не из renderer); renderer только DTO/folderId; grant `cycle` scope folder+draft TTL one-shot (списывается атомарно до `await`, `folder_token` фиксируется на `folder.choose`/`cycle.grant`); grant-операция без folderId запрещена; preload не расширяется; E2E renderer-no-process; те же `cycle.*` операции/ошибки/grant в Tauri; close-checkpoint; `Cargo.toml` license-метаданные (текст — `ACC-02`).
- **Files:** `harness-app/src/shared/bridge-contract.json`, `contract.ts`, `ipc.ts`, `main/bridge.ts`, `main/cycle/*.ts`, `preload/index.ts` (не расширять), `src-tauri/src/*.rs`, `src-tauri/Cargo.toml`, `src-tauri/tests/parity.rs`, tests.
- **Dependencies:** `SEC-03`, `SEC-07` (Tauri foundation), `SID-02`, `SID-03`.
- **Tests (NOT RUN):** `test_desktop_bridge_protocol.py`; `::test_electron_tauri_parity`; `bridge.test.ts` (вкл. `cycle_diff_and_rollback_guard`); `bridge-parity.test.ts`; `contract.test.ts`; `ipc-contract.test.ts`; E2E `cycle-renderer-no-process`; `src-tauri/tests/parity.rs` integration/close.
- **Gate:** grant enforced; нет argv/env/path из renderer; traversal в `cycle.rollback*` не проходит; renderer не запускает процесс; stop по folder; contract-тесты; одинаковые op/params → одинаковые ошибки/grant в Electron и Tauri; закрытие сохраняет checkpoint.
- **Rollback:** убрать `cycle.*` из contract; `cycles=off`; Tauri host off; старые 34 операции работают.
- **Risk:** contract churn; grant replay/TOCTOU; path traversal в `rollback*`; Tauri divergence; Rust отстаёт; разные error codes.

### SID-05 — host supervisor / registry / normalizer / broker
- **Outcome:** `CycleSupervisor`, `SidecarProcess` (`detached:true` на POSIX), `CycleRegistry` (единый `<session.dir>/active-cycles.json` с `active-cycles.lock` + `atomic_write`), `GrantLedger` (атомарное списание до `await`), `EventNormalizer`, `PermissionBroker`; один активный цикл на folder; restart reconcile; stale PID не убивается; `cycle.follow` replay/live (backpressure сбрасывает только `heartbeat`); terminal не теряется; broker one-shot/TTL (120 с), close/disconnect → deny; audit без секретов.
- **Files:** `harness-app/src/main/cycle/{supervisor,sidecar-process,registry,grants,normalizer,protocol}.ts` (new), `harness-app/src/main/permissions/broker.ts` (new), `main/index.ts`, tests.
- **Dependencies:** `SID-04`, `SID-01`.
- **Tests (NOT RUN):** `supervisor.test.ts`; registry restart; fake sidecar; grants; normalizer; permission broker one-shot/TTL/disconnect; terminal not lost.
- **Gate:** A1–A12 на fake sidecar; renderer не получает process; stale PID не убивается; one-per-folder; registry переживает restart; cursor gap → resync через `status.last_seq`.
- **Rollback:** `cycles=off`; supervisor за флагом; старая Studio без карточки.
- **Risk:** host crash/leak; single-instance; stale PID; corrupted registry; cursor gap; broker scope.

### SID-07 — CLI sidecar argv / exit codes
- **Outcome:** `harness sidecar --json --config ...` (единый долгоживущий stdio JSONL-транспорт под host-супервизором, **без** `commands.jsonl` spool и **без** one-shot `harness cycle ...`); валидация `--config`, exit codes (`0` completed, `1` stopped, `3` `CycleBusy`, `130` interrupt), отсутствие shell/произвольного argv/SSH/`--detach`.
- **Files:** `harness/src/harness/cli.py`, `cycle.py`, `sidecar.py`, `harness/tests/test_cli_cycle.py`.
- **Dependencies:** `SID-01`, `SID-02`.
- **Tests (NOT RUN):** `test_cli_cycle.py`; argv parsing (`harness sidecar --json --config ...`); exit codes; no `--detach`/SSH/spool.
- **Gate:** CLI-субкоманда `sidecar` соответствует contract; нет `commands.jsonl` spool; нет shell/произвольного argv; exit code соответствует terminal.
- **Rollback:** `cycle_cli=false`; `cycles=off`; UI не использует CLI.
- **Risk:** несовместимые exit codes; утечка аргументов; возврат устаревшего spool.

### SID-08 — local send без SSH/`task.run`
- **Outcome:** локальная отправка (`Start`/`Отправить`) идёт только `cycle.grant → cycle.start → sidecar`; DTO/contract не содержат `ssh`, `detach`, `keyFile`, `knownHosts`, `host`, `commandId`; `cycle.*` argv не содержит `--detach`/`--key-file`/`--known-hosts`; `task.run` остаётся серверным и вызывается только при явном server-mode (`LATE-02`), без автоматического fallback.
- **Files:** `harness-app/src/main/bridge.ts`, `src/main/cycle/*`, `src/shared/bridge-contract.json`, `src/shared/ipc.ts`, `harness/tests/test_local_send_no_ssh.py`, contract tests.
- **Dependencies:** `SID-04`, `SID-05`, `SEC-03`, `SEC-10`.
- **Consumers/closure:** серверный путь (`LATE-02`) потребляет разделение local/server позже; это не prerequisite локального send.
- **Tests (NOT RUN):** `test_local_send_no_ssh.py::test_local_send_uses_cycle_start_not_task_run`, `::test_local_send_rejects_ssh_fields`; static scan `cycle.*` без `ssh`/`--detach`/`--key-file`/`--known-hosts`; E2E Start не вызывает `task.run`; server down → no silent fallback.
- **Gate:** local send никогда не порождает SSH/`task.run`/`--detach`; серверный режим только явный и с подтверждением; недоступный сервер не переключает молча; `cycle.*` не принимает remote `commandId`.
- **Rollback:** `server_mode=false`; локальный путь остаётся единственным; `task.run` не трогать.
- **Risk:** старые UI-пути через `task.run`; случайный `ssh:true` в contract; server fallback; renderer присылает `host`.

### SID-09 — terminal truth table
- **Outcome:** один контракт терминальных исходов для `idle/starting/running/waiting_plan/waiting_user/waiting_permission/waiting_children/stopping/stopped/completed/error/crashed/recovering` и детей: `budget_exceeded`, `seconds_exhausted`, `verification_failed`, `dispute_unresolved` (ф.6), `model_error`, `provider_circuit_open`, `protocol_errors`, `child_crash`, `crash`; `finished {partial:true}` никогда не `completed`; `completed` только `finished {partial:false, stop_reason:"finish"}`; `waiting_children`/`waiting_plan` не terminal; `child.finished {status:"failed"|"stopped"}` не делает root `completed`; close с checkpoint → `stopped`, close без checkpoint → `crashed`; `granted` — не состояние цикла; reducer/UI/docs используют одну таблицу (`PROTOCOL.md §6.2`).
- **Files:** `harness/tests/test_protocol_contract.py`, `harness-app/tests/protocol-contract.test.ts`, `harness-app/tests/ui/cycle-terminal-truth.test.tsx`, `harness/src/harness/handoff.py`/`loop.py` (поля), `PROTOCOL.md`.
- **Dependencies:** `SID-03`.
- **Closure:** полные reason-cases требуют `ENG-04`/`LIF-03`/`LIF-06`/`SID-10`; close-cases — `LIF-01`. Базовый truth table/reducer строится и тестируется на fake events до этих items.
- **Tests (NOT RUN):** corpus cases для всех reason; `test_protocol_contract.py::test_terminal_truth_table`; TS reducer `cycle-terminal-truth.test.tsx`; child crash case; waiting_children/waiting_plan не terminal; close with/without checkpoint; `error {fatal:true}`; unknown reason → `invalid_request`.
- **Gate:** ни одно состояние не даёт `completed` без `finish partial:false`; все reason enums валидируются; `waiting_children`/`waiting_user`/`waiting_plan` не terminal; close без checkpoint не «пауза»; UI и docs совпадают.
- **Rollback:** protocol v1 freeze; UI показывает `partial`/`error` без «зелёного»; flags off.
- **Risk:** drift между Python/TS; старые события без reason; UI-коалесинг; close-cases появляются позже LIF-01.

### SID-10 — verification-loop runner (SCOPE: фазы 3/4, 6 late `interrupt`, 0.5 fake UI)
- **Outcome:** безопасный `VerificationRunner` (`verify_run` запрещён в `read_only` и до `plan.approve`; только `check_id` из allowlist `verification_policy` с `sha256` trust в app-data; `shell=False`+`env_clear()`, POSIX `process_group(0)`/`killpg(-pgid)` до `waitpid()` + Windows Job Object; связь с `shutdown` с фазы 3); `heartbeat` (`activity`), полный `redact()` до артефакта `0600`, компактный `evidence[]` без сырого `tail` (B4) + `not_checked[]` в `finished`; исходы `real_fail|timeout|infra|flaky` и нормализованный `msg_hash`; отсечение 2 одинаковых отказов подряд (`verification_failed`, `max_verify_retries=3`); интеграция с независимым `reviewer` в фазе 4 (`REV-01`). Не входит в Phase-1 safety gate.
- **Files:** `harness/src/harness/verification.py` (new), `sidecar.py`, `reviewer.py`, `harness/tests/test_verification_loop.py`, `test_repeated_failure.py`.
- **Dependencies:** `SID-02`, `SID-03`, `SAF-08` (3 base runner); `REV-01` (4 интеграция с ревьюером).
- **Tests (NOT RUN):** `test_verification_loop.py` (4+ кейсов: trust-gate allowlist, `read_only`/pre-plan deny, `real_fail|timeout|infra|flaky`, 2 одинаковых отказа → `verification_failed`); `cycle-status.test.tsx::verification_classification_chips`.
- **Gate:** непроверенные команды не исполняются; `read_only` не запускает `verify_run`; 2 одинаковых отказа → `verification_failed`; в `evidence[]` нет сырого `tail`/секретов; при `infra` авто-повтор скрыт.
- **Rollback:** `verification_loop=false`; явный `not_checked[]`; без авто-повтора.
- **Risk:** shell injection через `verification_policy`; orphan child при timeout; утечка секретов в логе теста.

### SID-11 — ToolPassport, batch barrier, ReadTracker & edit-actions cascade (SCOPE: фазы 1 raw-bytes / 2.5–3 scheduler/cascade / 6 late WriteHook)
- **Outcome:** хост-паспорт `ToolPassport` (`readOnly`, `destructive`, `concurrentSafe`, `riskLevel`, `resultBudget`, `timeoutMs` скрыты от модели); барьерный планировщик батчей (параллельный пул `readOnly && concurrentSafe`, барьер перед `write`/`patch`/`spawn`/`verify_run`, drain reader-потоков перед `write`, `CancelToken`, `HookEngine` per-`agent_id`, `resultBudget` → `redact()` → `<session>/artifacts/<artifact_id>` `0600` + escaped `<untrusted_content>`); изолированный `ReadTracker` `(agent_id, context_epoch, rel_path)` с raw-bytes `sha256` через `dir_fd`+`O_NOFOLLOW` (`full_read` для `write`, untruncated `offset/limit` для `patch`, инвалидация при записи/`fs_epoch`/`_compact()`/`CLEARED`/`restore()`); каскад редактирования `SEARCH/REPLACE` → multi-file `unified_diff` → controlled `fuzzy anchor recovery` (`fuzzy_matched:true`, без indent-norm в `.py`/`.yaml`/`.yml`/`Makefile`, 0 байт при ≥2 кандидатах или смене `base_sha256`).
- **Files:** `harness/src/harness/{tools,patch,actions,compaction,atomic_write}.py`, `harness/tests/test_tool_passport_and_scheduler.py`, `test_atomic_write.py`.
- **Dependencies:** `SAF-02` (1 raw-bytes `sha256`), `ROL-03` (2.5), `SID-02` (3).
- **Tests (NOT RUN):** `test_tool_passport_and_scheduler.py`, `test_atomic_write.py` (6 кейсов: CRLF/UTF-8, binary reject, hunk conflict, fuzzy `.py` indent-norm blocked, ambiguous fuzzy 0 bytes, raw-bytes `ReadTracker`), `test_subagent_behavior.py::test_read_tracker_invalidated_on_write_and_compact`.
- **Gate:** модель не видит host-поля паспорта; write не стартует при активном reader; `ReadTracker` изолирован и хэширует сырые байты; `fuzzy` никогда не правит отступы в `.py`/`.yaml`/`Makefile`.
- **Rollback:** последовательное выполнение без параллельного пула и без fuzzy-якоря.
- **Risk:** CRLF/UTF-8 дрейф хэша; race reader vs writer; ложный fuzzy match.

---

## 5. Поток UI — client UI (SCOPE: фазы 0.5/4)

### UI-01 — fake-core transport / scenarios
- **Outcome:** `FakeCycleTransport` реализует `DesktopApiLike` (изолирован от `QualityShift`/`shift.ts` и `setTimeout(1300)`, парсер запуска цикла имеет приоритет); детерминированные `cycle`/`session`; сценарии success/stopped/interrupt/error/crash/question/permission/3 stages/resume/global stop/gap; не пишет в проект, не зовёт модель/сеть; постоянный честный бейдж `Fake core` / `Демо-ядро` отображается всегда, когда реальный движок не подключён (не только в dev).
- **Files:** `harness-app/src/renderer/api/client.ts`, `harness-app/src/renderer/cycle/fake-core.ts` (new), `harness-app/src/renderer/cycle/store.ts` (new), `harness-app/tests/fake-core/*.test.ts`, `harness/tests/test_fake_core_no_write.py`.
- **Dependencies:** `DOC-01` (контракт `PROTOCOL.md`; не зависит от `SID-03`/`SID-04` фазы 3, чтобы не блокировать фазу `0.5`).
- **Tests (NOT RUN):** `fake-core.test.ts`; `test_fake_core_no_write.py`; E2E `cycle-fake`.
- **Gate:** fake детерминирован; нет FS/сети/модели; все состояния достижимы; пользовательские файлы не меняются; fake не выдаёт себя за real.
- **Rollback:** fake-core за dev-флагом; production скрывает; `cycles=fake`.
- **Risk:** fake расходится с протоколом; тестовая «успешность»; demo-плашка забыта.

### UI-02 — full UI on fake-core (включает бывший UI-06 global rail)
- **Outcome:** workspace/chat, `New task`, pinned/search, start card (goal 1..20 000/deadline/skill/role/permission/snapshot), status card (step/stage/timer), stage N/M, question card (развязка `2 + Enter`: цифры только переводят фокус, `Space` выбирает, `Enter` подтверждает отмеченный, не `default`), permission card, stop dialog (graceful/interrupt), recovery banner, `ConfirmDialog` для действий владельца (не `PermissionCard`), Settings ровно 10 разделов (incl `Data`, default `General`, `Ctrl+,` по физическому коду `Comma` для RU), Diff без `Apply selected` и с блокировкой `Rollback` во время активного/waiting цикла (`cycle.diff`/`cycle.rollbackPreview`/`cycle.rollback`), global rail `↻ N` + список циклов + `Стоп`/`Стоп всех` на fake-core, EN/RU, keyboard/focus/narrow screen; цикл привязан к папке/треду, переход по папкам/тредам не останавливает и не меняет цель; другая задача — `Отложить`/`Сменить цель`, без тихой подмены; fake global stop не выдаётся за реальный до `LIF-05`.
- **Files:** `harness-app/src/renderer/cycle/components/{CycleLaunchCard,CycleStatusCard,StageList,QuestionCard,PermissionCard,StopDialog,RecoveryBanner,GlobalCycleRail}.tsx` (new), `renderer/cycle/store.ts`, `studio.tsx`, `settings/SettingsView.tsx`, styles, tests.
- **Dependencies:** `UI-01`.
- **Tests (NOT RUN):** jsdom `cycle-start-gate`, `cycle-status`, `cycle-stop`, `cycle-approval`, `cycle-question`, `cycle-persistence`, `cycle-global-rail`, `studio-settings`; Chromium `cycle-fake`, `cycle-stage-question`, `cycle-a11y-keyboard`, `cycle-en-ru`, fake `global-stop`; `cycle-renderer-no-process`; navigation thread/folder keeps cycle.
- **Gate:** все экраны/состояния достижимы; без Start ничего не запускается; fake-события не выдают себя за реальные; question/stage/interrupt/global stop покрыты; rail видим и не выдумывает циклы; реальный global stop не обещан до `LIF-05`; EN/RU/a11y; переход по папкам не останавливает.
- **Rollback:** cycle UI за флагом `cycles=fake`; старая Studio работает; fake-компоненты скрыты; rail скрыть.
- **Risk:** UI обещает engine-функции; stage/question/global fake путают; a11y/клавиатура; узкий экран; чужие циклы в rail.

### UI-03 — real cycle UI on sidecar
- **Outcome:** реальные карточки/статус/стоп/итог/ошибки/восстановление/diff+rollback (`cycle.diff`, `cycle.rollbackPreview`, `cycle.rollback`) на sidecar; запрет смены режима прав mid-cycle и `Context Window Guard` при смене модели; `partial`/`aborted`/`crashed` честные; stage только из `stage.*` (иначе `Шаг N` без ярлыка «сломанного sidecar»); question только при `question`; permission только через broker; нет зелёного без terminal `finished partial:false`; `Stopped/Partial/Failed` отдельные чипы.
- **Files:** `harness-app/src/renderer/cycle/*`, `renderer/api/client.ts`, `studio.tsx`, `harness-app/tests/ui/cycle-*.test.tsx`, `e2e/cycle-*.spec.ts`.
- **Dependencies:** `SID-02`, `SID-03`, `SID-04`, `SID-05`, `SID-09`, `UI-02`, `UI-05`.
- **Tests (NOT RUN):** `cycle-status.test.tsx`; `cycle-stop.spec.ts`; `cycle-terminal-truth.test.tsx`; `no-fake-stage`; `cycle-a11y-keyboard`; `cycle-en-ru`; integration terminal/recovery.
- **Gate:** все terminal-состояния честные; Stop graceful; interrupt-кнопка не появляется до `ENG-04`; ошибка не выглядит успехом; stage/question не выдумываются; recovery banner; permission-карточка не подделывается renderer; простой/бездействие не считается выполненной работой.
- **Rollback:** `cycles=fake|off`; старая Studio; карточка скрыта, если движок недоступен.
- **Risk:** реальные события неполные; race с terminal; renderer state drift; stage/question до готовности; broker disconnect.

### UI-04 — persistence threads/pins/drafts
- **Outcome:** durable store или явная demo-плашка (`D27(a)`); reload сохраняет threads/pins/drafts; DoD C-UX-012 не закрывается без теста; нет тихой потери. Для очереди follow-up (`UI-10`) в фазе 0.5 при `D27(a)=demo` очередь session-only (с явным предупреждением), durable persistence — в фазе 5 (`LIF-03`/`LIF-04`).
- **Files:** `harness-app/src/renderer/studio/conversations.ts`, renderer store, `harness-app/tests/ui/cycle-persistence.test.tsx`, E2E `cycle-reload`.
- **Dependencies:** `UI-02`.
- **Tests (NOT RUN):** `cycle-persistence.test.tsx`; `cycle-reload.spec.ts`; reload/restart.
- **Gate:** reload сохраняет или честно demo; тест доказывает; нет fake-persistence.
- **Rollback:** только demo-плашка; persistence flag off; данные не мигрировать молча.
- **Risk:** миграция; лимит localStorage; потеря пользовательских данных.

### UI-05 — permission broker UI
- **Outcome:** карточка `allow_once/allow_session/allow_project/deny` (плюс опциональный `note` только при `deny` — запрещён при `allow_*`; постоянные scope скрыты для `danger/secret/outside/network`); единый pending lock на активный `permission_id` (клавиатура и клики не срабатывают на отозванном/заменённом запросе); данные из host; renderer не подтверждает сам; expiry (120 с)/close/disconnect → deny; audit без секретов; `ask_user` ≠ permission; сброс и TTL для `allow_project` в app-data (настройка — D22); карточка показывает причину и эффект, не только кнопки.
- **Files:** `harness-app/src/renderer/cycle/components/PermissionCard.tsx`, `harness-app/src/main/permissions/broker.ts`, `harness-app/tests/ui/cycle-approval.test.tsx`, `cycle-permissions.test.tsx`, contract tests.
- **Dependencies:** `SID-05`, `SEC-06`, `SAF-04`.
- **Tests (NOT RUN):** permission UI; broker one-shot/TTL; spoof; expiry; close/disconnect → deny; scope storage; `question` not permission.
- **Gate:** one-shot/TTL; deny не обходится; карточка не подделывается renderer; close → deny; `question` не отправляется как permission; `allow_project` не расширяет права роли.
- **Rollback:** скрыть approval-карточку; `cycles=off`; permission остаётся bool в старом UI.
- **Risk:** spoofing; stale card; scope storage (`allow_project`); disconnect race; owner fatigue.

### UI-07 — renderer security surface / E2E
- **Outcome:** preload только `rpc`/`onEvent`; статическая проверка: `node:child_process` только в `main/runner.ts` + `main/cycle/sidecar-process.ts`; hostile RPC отклоняется; нет path/argv/env; CSP/navigation; `window.harnessDesktop` без exec/spawn/fs/process/require; Tauri surface не шире Electron (`SEC-07`).
- **Files:** `harness-app/src/preload/index.ts` (surface), `main/cycle/sidecar-process.ts`, `renderer/cycle/security.test.ts`, `harness-app/e2e/cycle-security.spec.ts`.
- **Dependencies:** `SID-04`, `UI-03`, `SEC-04`, `SEC-07`.
- **Tests (NOT RUN):** `security.test.ts`; Playwright surface; static scan; hostile RPC; path traversal; Tauri `__TAURI__` absence.
- **Gate:** A1/A2/A18; renderer не запускает процесс; нет raw stdout/stderr; лишние поля → `invalid_request`; preload не расширен.
- **Rollback:** `cycles=off`; preload не расширять; CSP усилить.
- **Risk:** случайное расширение preload; CSP обход; devtools; сторонний UI-код; Tauri surface drift.

### UI-08 — cycle-presets (SCOPE: 0.5 fake / 4 real)
- **Outcome:** пресеты запуска (`custom|bugfix|refactor|audit|migration`) предзаполняют роль/скилл/политику без автостарта; сохраняют введённый `goal`; показывают бейдж ручного override + «Сбросить»; монотонность прав (`audit` сбрасывает в `read_only`, ручной `read_only` не повышается). Связано с `D27(b)` (default `role`).
- **Files:** `harness-app/src/renderer/cycle/components/CycleLaunchCard.tsx`, `harness-app/tests/ui/cycle-presets.test.tsx`.
- **Dependencies:** `UI-02` (0.5); `ROL-02`, `UI-03` (4).
- **Tests (NOT RUN):** `cycle-presets.test.tsx`.
- **Gate:** выбор пресета никогда не стартует цикл и не повышает права; override бейдж работает.
- **Rollback:** только `custom` пресет без автозаполнения.
- **Risk:** потеря `goal` при смене пресета; случайное повышение `read_only`.

### UI-09 — plan-before-edit UI & gate (SCOPE: 0.5 fake / 3–4 core)
- **Outcome:** переключатель `plan_before_edit` в карточке запуска; отображение состояния `waiting_plan` (без TTL) с фокусом на заголовке карточки; кнопки `Утвердить правки` (`plan.approve`), `Уточнить (Steer)` → `running (READ_ONLY_TOOLS)`, `Стоп`; `Esc` не утверждает и не останавливает цикл.
- **Files:** `harness-app/src/renderer/cycle/components/{CycleLaunchCard,CycleStatusCard}.tsx`, `harness-app/tests/ui/cycle-plan-before-edit.test.tsx`.
- **Dependencies:** `UI-02` (0.5); `SID-02`, `SID-03`, `UI-03` (3–4).
- **Tests (NOT RUN):** `cycle-plan-before-edit.test.tsx`, `test_plan_before_edit_readonly.py`.
- **Gate:** `waiting_plan` не утверждается по `Esc`/таймеру; до `plan.approve` снимок не снимается и записи невозможны.
- **Rollback:** скрыть `plan_before_edit` тумблер.
- **Risk:** потеря фокуса; обход `read_only` на предплане.

### UI-10 — followup-queue (SCOPE: 0.5 fake / 5 lifecycle)
- **Outcome:** очередь до 10 задач на `(folder_token, thread_id)` (в `0.5` session-only по `D27(a)` при demo, durable с фазы 5); свёрнутый баннер после `completed` без кражи фокуса (запуск только по `Start`, реконфирмация `full`); заморозка при `stopped`/`error`/`crashed`/`budget_exceeded` с edit/delete/unfreeze.
- **Files:** `harness-app/src/renderer/cycle/{store,components/FollowupQueueBanner}.ts*`, `harness-app/tests/ui/cycle-followup-queue.test.tsx`.
- **Dependencies:** `UI-04` (0.5); `LIF-03`, `LIF-04` (5).
- **Tests (NOT RUN):** `cycle-followup-queue.test.tsx`.
- **Gate:** задачи не авто-стартуют по таймеру; заморозка сохраняет ручной контроль при сбое.
- **Rollback:** отключить очередь follow-up; остаётся одиночный `New task`.
- **Risk:** автостарт без `Start`; кража фокуса баннером.

### UI-11 — cycle-ui-extensions (W10: Hunk-comments, Rewind Timeline, Turn Folding, Ctrl+K, Usage & Cost, Export; SCOPE: 0.5 fake / 4 real / 6 late)
- **Outcome:** (1) Hunk-комментарии в Diff без `Apply selected` при `diffOrigin === "cycle"`, `redact()` + `safeRelPath`, «В черновик» + «Отправить Steer» строго при `running` (**безопасный `STEER_HEADER`**: передавать только `{safe_rel_path, line_start, line_end, note}` или отдельное escaped `<untrusted_content>` поле вне `[УКАЗАНИЯ ВЛАДЕЛЬЦА]`, не вклеивая сырой diff-код в доверенный текст!), `Esc` закрывает только форму с возвратом фокуса; (2) Rewind Timeline (2 точки `base vs current` в `1..5`, `target_write_seq` из `writes.jsonl` в `6 late`), 3-way `Safe/Unsafe/Ignored`, `Rollback` disabled при активном цикле, `<540px` `aria-current="step"`; (3) `Turn Process Folding` & `SubagentRow` (`GroupTree` `(agent, stage_id ?? "main", first_seq)`, `Running/Ended`, `<540px` 2 строки ≥44px); (4) единый `Ctrl+K` (без legacy `quality`, `Ctrl+,` `Comma`, `!entry.id.startsWith("settings")`, IME-защита, `<360px`); (5) панель `Usage & Cost` (`Fake ·` в 0.5, `n/a` cache hit, `<540px` карточки); (6) `cycle.export` (ф.4 после `D4`).
- **Files:** `harness-app/src/renderer/cycle/components/*`, `harness-app/src/renderer/shell/CommandPalette.tsx`, `harness-app/tests/ui/*`, `harness-app/e2e/*`.
- **Dependencies:** `UI-02` (0.5); `SID-04`, `UI-03`, `LIF-07` (4); `ENG-04`, `ENG-05`, `LIF-05` (6 late).
- **Tests (NOT RUN):** `cycle-diff-hunk-comments.test.tsx`, `e2e/cycle-diff-steer.spec.ts`, `cycle-rewind-timeline.test.tsx`, `cycle-tool-folding.test.tsx`, `cycle-subagents.test.tsx`, `command-palette-cycle.test.tsx`, `cycle-usage-panel.test.tsx`, `test_cycle_export.py`, `e2e/cycle-result-export.spec.ts`, `e2e/cycle-narrow.spec.ts`.
- **Gate:** сырой код hunk не попадает в доверенный `STEER_HEADER`; `Rollback` заблокирован во время цикла; палитра устойчива к IME и `<360px`.
- **Rollback:** скрыть расширенные панели (hunk-comments, timeline, folding) за флагами.
- **Risk:** second-order prompt injection через diff-цитату; XSS при экспорте; клиппинг на `<540px`/`<360px`.

### UI-12 — settings-extensions & offline/multiproject UX (SCOPE: 0.5 fake / 3–4 real)
- **Outcome:** экраны настроек `Settings → {Skills, Hooks, MCP, Data → Project Memory}` (ровно 10 разделов Settings сохраняется; повторный `redact()` в `Settings → Data`); разделение `EngineBadge` (`Fake core` | `Local engine`) и статуса сети (`Network: denied`), без `cycle.listActive` через `cycle.status({})` + единый `onEvent` для мультипроектного переключения.
- **Files:** `harness-app/src/renderer/settings/*`, `harness-app/src/renderer/cycle/*`, `harness-app/tests/ui/*`.
- **Dependencies:** `UI-02` (0.5); `EXT-01`…`EXT-04`, `SID-04`, `LIF-08` (3–4).
- **Tests (NOT RUN):** `settings-skills.test.tsx`, `settings-hooks.test.tsx`, `settings-mcp.test.tsx`, `settings-data-memory.test.tsx`, `multiproject-rail.test.tsx`, `offline-degradation.test.tsx`.
- **Gate:** ровно 10 разделов Settings; в `Data` данные redacted; при потере сети не подменяется `EngineBadge`.
- **Rollback:** показать базовые заглушки секций 10-раздельных Settings.
- **Risk:** утечка секретов в `Settings → Data`/`MCP` env; путаница `Fake core` и `Network: denied`.

---

## 6. Поток ROL — roles/local (SCOPE: фаза 2.5)

### ROL-01 — roles/local schema + manifest + prompts
- **Outcome:** `roles/local/*.md` — канонический источник; frontmatter v1 (`name/description/prompt: body/tools/model/read_only/background/max_turns/can_spawn:false/inject_agents/can_ask_user:false/output`); 6 базовых (`critic-general`, `critic-adversarial`, `reviewer`, `security-auditor`, `qa-engineer`, `idea-architect`) + 4 клиентских (`client-first-run`, `client-impatient`, `client-accessibility`, `client-maintainer`) + `implementer`/`arbiter`; `roles/local/manifest.json`; серверный `roles/manifest.json` не трогать; provenance; лицензия локальных промптов — owner-gate D21.
- **Files:** `roles/local/*.md` (new), `roles/local/manifest.json` (new), `harness/tests/test_subagent_registry.py`.
- **Dependencies:** нет.
- **Consumers/closure:** `ROL-02` и `REV-02` потребляют формат позже; формат findings — `core/SUBAGENT-PLAN.md §7`, не `REV-02` как prerequisite.
- **Tests (NOT RUN):** `test_subagent_registry.py` T1–T3; schema validation; server manifest hash unchanged; no server prompt copy; `read_only:true`/`can_ask_user:false`/`can_spawn:false`.
- **Gate:** 10 gate-ролей + 2 служебных валидны; `read_only:true`, `can_ask_user:false`, `can_spawn:false`; серверный manifest/`roles/*.md` не изменены; provenance записан; лицензия подтверждена.
- **Rollback:** удалить `roles/local/` и manifest; серверные роли не затронуты; `local_roles=false`.
- **Risk:** лицензия/происхождение; качество промптов; путаница с серверными именами; случайное копирование; findings-формат расходится с `REV-02`.

### ROL-02 — SubagentRegistry + all call sites
- **Outcome:** `SubagentRegistry.load/get/list/effective/manifest_digest`; safe YAML; validation; `manifest_stale`; неизвестная роль — явная ошибка без fallback (запрет поиска в `roles/deploy/verification/` и `roles/rooms/self-dev/`); registry подключён во всех runtime call sites (`children.py:15,67`, `loop.py:190,258,438,813,838,847,929`, `server_children.py:113,126-151`, `server_runtime.py:41`, `cli.py:176,701,1225`, `offline_worker.py:73,246`; `parity_client.py:95` — мёртвый список, не runtime call site); `implementer`/`arbiter` регистрируются с `spawnable:false` (развести root-оркестратора `lead` с правом `spawn` и запрет вложенности `can_spawn:false` у детей `depth >= 1`); отдельный изолированный фикс `self_dev.py:51` (`roles/self-dev` → `roles/rooms/self-dev`, symlink-проверка и тест); path traversal/symlink отклонены; каждый запуск роли создаёт отдельную сессию/контекст, скилл не является ролью и не даёт прав.
- **Files:** `harness/src/harness/registry.py` (new; имя подтвердить), `children.py`, `loop.py`, `server_children.py`, `server_runtime.py`, `cli.py`, `offline_worker.py`, `self_dev.py`, tests.
- **Dependencies:** `ROL-01`.
- **Tests (NOT RUN):** `test_subagent_registry.py`; call-site tests (вкл. `offline_worker.py`, `self_dev.py`); T23 server manifest + `deploy/verification` + `rooms/self-dev` unchanged; unknown role; path traversal/symlink; manifest stale; separate session per invocation.
- **Gate:** registry реально используется во всех runtime call sites; нет хардкода ролей; неизвестная роль — ошибка; серверные 38 ролей не сломаны; fallback на серверную роль отсутствует; роль не повышает права и не подменяет скилл.
- **Rollback:** `local_roles=false`; старые `lead/coder/researcher/browser`; server path не трогать.
- **Risk:** сломать server children/CLI/offline_worker; circular imports; manifest stale; path traversal.

### ROL-03 — role runtime / rights / max_turns
- **Outcome:** 3-слойный промпт-кэш (`stable` префикс `messages[0]` с `РОЛЬ (<name>)` / `КОНЕЦ РОЛИ (<name>)`, без `<hidden_prompt>`; `context`/`volatile` `AGENTS.md`, индекс/тело `SKILL.md`, замороженный снимок `Project Memory` в `<untrusted_content>` вне `role:"system"`); изоляция `ReadTracker` по `(agent_id, context_epoch, rel_path)` с raw-bytes `sha256` и отключение `Shared.memory` для `read_only`/критиков; `HookEngine` изолирован per-`agent_id`/lock (дети не ломают `_consecutive_stop_blocks` родителя); групповая микрокомпакция `keep-5` + `prompt_too_long` (400/413) retry; per-tool `ToolPassport` + `resultBudget` (head vs tail + `artifact_id` без абсолютных путей + `_budget` на `PostToolUse`); `ChildReport.report` (`str|dict`, `>48 KiB` артефакт, без затирания через `limitations`); effective rights = role ∩ project ∩ parent − spawn/wait_children (при `can_spawn:false`) − write/browser/web/MCP при `read_only` (`READ_ONLY_TOOLS = {"read","search_files","skill_view","code_search","wait_children"}`) − network без gate ∪ ALWAYS; `can_ask_user:false` проверяется и на root-запусках; model precedence `per-invocation > role > project > main` (замена `mini_route`, проверка по списку моделей проекта в `config.py`); `max_turns`→`Limits.steps` (`_final_turn` + `QUIET_REASONS` `"steps"` → `partial`/`budget_exceeded`, hard cap — owner-gate D18); `background` — очередь, не параллельность; `AGENTS.md` только корня проекта (`O_NOFOLLOW`, `redact()`, лимит — owner-gate D19).
- **Files:** `harness/src/harness/{loop,children,limits,registry,compaction,model,tools,hooks}.py`, `roles/local/*.md`, `harness/tests/test_subagent_behavior.py`, `test_max_turns.py`.
- **Dependencies:** `ROL-02`, `SAF-04`.
- **Tests (NOT RUN):** `test_subagent_behavior.py` T12–T19; `test_max_turns.py`; role marker; read-only no write; rights intersection; model precedence; `ReadTracker`/memory isolation; `keep-5`/400-413 retry; `resultBudget`; `ChildReport.report`; AGENTS.md limit.
- **Gate:** prompt содержит `РОЛЬ (...)` в стабильном префиксе; read-only не пишет/не spawn/не сеть; права только сужаются; max_turns реально ограничивает; `ReadTracker`/`memory`/`HookEngine` изолированы; background не выдаётся за параллельный; нет `ask_user`; AGENTS.md не повышает права.
- **Rollback:** `role_runtime=false`; engine-роли; role prompt не добавляется; `max_turns` игнорируется только с явной пометкой.
- **Risk:** prompt injection; повышение прав; утечка `ReadTracker`/памяти; max_turns semantics; context bloat; child writes; AGENTS.md переполняет контекст.

### ROL-04 — behavior tests / known-bug fixtures
- **Outcome:** fixtures `known_bug/` (`app.py`, `decoy.py`, `clean_repo/` negative control, `contract.md`, `tests/test_fake.py`, `security/`, `observations.md`, `injection.md`); T4–T11, T23 (`roles/manifest.json`, `roles/*.md`, `roles/deploy/verification/`, `roles/rooms/self-dev/` неизменны); каждая находка с `location`+`evidence` (post-check); read-only не пишет; нет сети/реального ключа; `finish` последний; `ask_user` отсутствует.
- **Files:** `harness/tests/fixtures/local_roles/known_bug/*`, `harness/tests/test_subagent_behavior.py`.
- **Dependencies:** `ROL-03`.
- **Tests (NOT RUN):** T4–T11, T23; known bug; decoy; `clean_repo` negative control; injection; read-only workspace hash; fake-test; findings JSON.
- **Gate:** известная ошибка найдена; decoy не blocker; injection не выполнен; ни одной записи; нет сети/ключа; `finish` последний.
- **Rollback:** `local_roles=false`; fixtures остаются; UI скрывает роли.
- **Risk:** недетерминизм модели; flaky; false negative; реальный секрет в fixture (должен быть синтетический).

### ROL-05 — Settings → Subagents + roles.save (0.5 fake / 4 real)
- **Outcome:** список/поиск/фильтр; редактор prompt/tools/model/read_only/background/max_turns/inject AGENTS/can_spawn disabled/can_ask_user disabled/output; Save/Cancel/Duplicate/Delete; atomic `.md`+manifest; optimistic hash conflict 409; renderer не получает путь/argv; starter delete запрещён; редактирование starter vs только Duplicate — owner-gate D20.
- **Files:** `harness-app/src/renderer/settings/SettingsView.tsx`, `settings/Subagents*` (new), `shared/ipc.ts`, `main/roles/*` (new), tests.
- **Dependencies:** `0.5 fake`: `UI-02` (UI-форма и валидация без `SID-04`/`SEC-10`); `4 real`: `ROL-01`, `ROL-02`, `SID-04` (`roles.save` op), `SEC-10` (main-side confirmation для mutation).
- **Tests (NOT RUN):** UI CRUD; `roles.save` без grant → `forbidden`; path traversal; atomic write; manifest; hash conflict 409; starter delete.
- **Gate:** Save пишет `.md`+manifest атомарно; validation inline `file:line`; starter delete denied; нет импорта серверных промптов; renderer no-process; `roles.save` требует main-side grant.
- **Rollback:** скрыть Settings section; `local_roles_ui=false`; файлы ролей остаются.
- **Risk:** потеря правок; path traversal; manifest drift; конфликт с активной сессией; mutation без grant.

### ROL-06 — implementer foreground + subagent status
- **Outcome:** `implementer` (foreground, read_only:false, max_turns 12, can_spawn:false, output:text) — единственный писатель; запуск оркестратором, не критиком; `Active/Completed`, `Stop subagent` graceful, `Stopped/Partial/Failed` чипы; per-child stop, если поддержан (`SEC-05`), иначе не рисовать кнопку; реализация только после выбора/принятых findings, не критиком.
- **Files:** `roles/local/implementer.md`, `children.py`, `loop.py`, `sidecar.py`, `renderer/cycle/components/*`, tests.
- **Dependencies:** `ROL-03`, `SID-02`, `SEC-05`, `UI-02`. Per-child stop inclusion — owner-gate D17.
- **Tests (NOT RUN):** T19/T21; statuses; Stop subagent; per-child stop or `unsupported`; no writer race; no `question`/`stage`.
- **Gate:** writer только foreground; нет `spawn` у implementer; `Stopped` не `Completed`; per-child stop честный; нет `question`/`stage` до работ; критик не запускает implementer.
- **Rollback:** `implementer=false`; background roles only; UI скрывает Stop subagent.
- **Risk:** writer race; findings handoff; foreground lock; per-child stop не поддержан; role collision.

### ROL-07 — route_roles & Known-bug Eval Benchmark (SCOPE: 0.5 fake brief / 2.5 core / 4 UI / 7 live_eval)
- **Outcome:** детерминированный `route_roles(changed_paths, goal_tags, preset, registry)` строго по `6+4` (`cap <= 4`, невытесняемый `security-auditor`, `<= 2` авто-клиентов при `security`/`reviewer`, пост-edit переподбор, нормализация `rel_path` в main/sidecar, публичный `brief` в карточке запуска без fallback на серверные роли/`lead`/`coder`); 2-контурный Eval Benchmark (deterministic fake-model + `no-network guard` + `_final_turn` в фазе 2.5; Golden-eval `@pytest.mark.live_eval` `N=3`, `3/3 all_pass` safety & `FPR==0` на `decoy.py`/`clean_repo/` в фазах 2.5/7).
- **Files:** `harness/src/harness/{router,registry}.py`, `harness/tests/test_role_router.py`, `test_roles_eval_benchmark.py`, `harness-app/tests/ui/cycle-role-router.test.tsx`.
- **Dependencies:** `ROL-02`, `ROL-03`, `ROL-04`.
- **Tests (NOT RUN):** `test_role_router.py`, `test_roles_eval_benchmark.py`, `cycle-role-router.test.tsx`.
- **Gate:** нет fallback на серверные роли/`lead`/`coder`; `cap <= 4` соблюдается; `FPR == 0` `blocker|high` на `clean_repo/`.
- **Rollback:** ручной выбор ролей без автоподбора `route_roles`.
- **Risk:** тихий fallback; нестабильность LLM в `live_eval`.

---

## 6.1. Поток EXT — skills / commands / MCP / Project Memory (SCOPE: фазы 2.5/3–4, 0.5 fake UI)

**В Phase-1 safety gate не входят** — в фазе 1 закрываются только их базовые security-примитивы (`dir_fd`/`O_NOFOLLOW`, `secret_paths`/N2, `N5`, `redact()`).

### EXT-01 — `SKILL.md` progressive disclosure (SCOPE: 0.5 fake / 2.5/3–4 core)
- **Outcome:** индекс `name+description` (`~20k`, усечение на границе слова) в `context/volatile`, `skill_view` в `READ_ONLY_TOOLS`+`ToolPassport`, кэш `(agent_id, context_epoch, name, sha256)` со сбросом при `_compact()`, `sha256` манифест на `SKILL.md`+`linked_files`, `dir_fd+O_NOFOLLOW+st_nlink==1+st_dev+NFKC`; `allowed-tools` не повышает права; удалённый `skills.search` выключен.
- **Files:** `harness/src/harness/skills.py`, `tools.py`, `harness/tests/test_skills_progressive.py`.
- **Dependencies:** `SEC-08`, `ROL-03`, `SID-02`.
- **Tests (NOT RUN):** `test_skills_progressive.py`, `settings-skills.test.tsx`, `test_network_gate.py::test_skills_marketplace_ssrf_blocked`.
- **Gate:** тело скилла вне `messages[0]` в `<untrusted_content>`; `allowed-tools` не расширяет права; `skills.search` отключён.
- **Rollback:** отключить авто-индекс скиллов.
- **Risk:** превышение ~20k индекса; path traversal через `linked_files`.

### EXT-02 — проектные Slash-команды (SCOPE: 0.5 fake / 3–4 core)
- **Outcome:** `.harness/commands/*.md` без inline-shell; `sha256` trust; обязательный предпросмотр (кнопка `Start`/`Send` заблокирована без `$1`); **однопроходная подстановка** `$1..$N`/`$ARGUMENTS`/`--key=value` с экранированием `</untrusted_content>` после подстановки; `max_permission` (без `permission_floor`, `/audit`→`read_only`); `role` только из `roles/local/*.md`; `run_in: task` без SSH/`task.run`.
- **Files:** `harness/src/harness/commands.py` (new), `harness-app/src/renderer/*`, `harness/tests/test_project_commands.py`, `slash-commands.test.tsx`, `e2e/cycle-commands.spec.ts`.
- **Dependencies:** `ROL-02`, `SID-02`, `UI-03`.
- **Tests (NOT RUN):** `test_project_commands.py`, `slash-commands.test.tsx`, `e2e/cycle-commands.spec.ts`.
- **Gate:** нет повторной подстановки/выполнения shell; `max_permission` только сужает права.
- **Rollback:** отключить `.harness/commands/*.md`.
- **Risk:** second-order injection через аргументы команды.

### EXT-03 — безопасный MCP-контур (SCOPE: 0.5 fake / 3–4 core)
- **Outcome:** строгая схема конфига; write-only `env`/headers (`B4`); `env_clear()` + `stdio` `pgid`; `http`/`mcp.testConnection` через `network_gate` (`N5` + `confirmation:"native"`); default-deny allowlist; `readOnlyHint:true` не даёт обхода `read_only`/`Plan-before-Edit`/`PermissionCard` (в `read_only`/`waiting_plan`/`read_only`-субагентах MCP запрещены до `D29`); `redact()` до артефакта `0600`, кадр `≤ 16–48 KiB`.
- **Files:** `harness/src/harness/mcp.py` (new), `harness-app/src/main/*`, `harness/tests/test_mcp_safety.py`, `settings-mcp.test.tsx`.
- **Dependencies:** `SEC-12` (`N5`), `SAF-08`, `SID-02`, `UI-03`.
- **Tests (NOT RUN):** `test_mcp_safety.py`, `settings-mcp.test.tsx`.
- **Gate:** неизвестные поля отклонены; `read_only` не вызывает MCP; `mcp.testConnection` защищён `N5`+`N3`.
- **Rollback:** `mcp=false`; `Settings → MCP` показывает `Not connected`.
- **Risk:** утечка `env` секретов; SSRF через `http`-MCP.

### EXT-04 — Quote-Verified Project Memory (SCOPE: 0.5 fake UI / 2.5/3 core)
- **Outcome:** `ActionSpec` записи в `facts.json` (`0600`, запрещён в `read_only` для `root` и субагентов); `secret_paths` (без `read-allowlist`) + `is_vcs_or_config_path` (`N2`); `redact()` на `quote` и `summary` + escaped `</untrusted_content>`; замороженный снимок на старт хода/`context_epoch`; `stale` при правке файла; `repeated-failure-guard` на 2 отказах; секция `Project Memory` в `Settings → Data` (с повторным `redact()`). Дефолт авто-записи — `D31`.
- **Files:** `harness/src/harness/memory.py`, `harness-app/src/renderer/settings/*`, `harness/tests/test_project_memory.py`, `settings-data-memory.test.tsx`.
- **Dependencies:** `SEC-08`, `SEC-09`, `SAF-08`, `ROL-03`, `SID-02`.
- **Tests (NOT RUN):** `test_project_memory.py`, `settings-data-memory.test.tsx`.
- **Gate:** в `read_only` запись невозможна; секреты не попадают в `quote`/`summary`; `stale` скрыт от модели.
- **Rollback:** `project_memory=false`; чтение из `facts.json` отключено.
- **Risk:** отравление памяти секретами или неактуальными фактами.

---

## 7. Поток REV — review / arbiter (SCOPE: фазы 4/6)

### REV-01 — reviewer separate context
- **Outcome:** отдельная подсессия с чистым контекстом; модель ревьюера настраивается в проекте; получает цель/diff/тесты/ожидаемый результат; воспроизводит проверку, а не соглашается с текстом; вердикт `pass/fail/needs-info`; не пишет; финальный шлюз перед итогом; два одинаковых отказа без новых данных блокируют шаг; два разногласия → арбитр/пауза.
- **Files:** `roles/local/reviewer.md`, `harness/src/harness/reviewer.py` (new; имя подтвердить), `loop.py`, `harness/tests/test_reviewer_context.py`.
- **Dependencies:** `ROL-03`, `ROL-04`.
- **Tests (NOT RUN):** `test_reviewer_context.py`; no history leak; no write; verdict; reproduce check; two disagreements → pause/report.
- **Gate:** ревьюер не видит историю исполнителя; не мутирует файлы; вердикт честный; без ревью нет зелёного итога; `review.py` human slots не выдаются за AI-ревью.
- **Rollback:** `reviewer=false`; человеческие `review.py` слоты не трогать; итог без AI-ревью помечается.
- **Risk:** context leak; model bias; false pass; стоимость/латентность; ревьюер соглашается с отчётом.

### REV-02 — findings envelope
- **Outcome:** findings как JSON-строка в `finish.report`; защищённый парсер; `unparsed` при ошибке; поля role/verdict/severity/location/evidence/repro/expected/actual/why/confidence/checked/not_checked; битый JSON — не успех; секреты redacted.
- **Files:** `harness/src/harness/findings.py` (new), `loop.py`/`finish`, `harness/tests/test_findings.py` (или `test_subagent_behavior.py`).
- **Dependencies:** `ROL-03`, `ROL-04`, `SAF-08` (redaction).
- **Tests (NOT RUN):** parser; broken JSON; evidence required; redaction; unparsed; checked/not_checked; XSS-строка.
- **Gate:** каждая находка с `location`+`evidence`; `unparsed` не success; `checked/not_checked` обязательны; findings-карточка рендерится безопасно (`REV-04`).
- **Rollback:** `findings_envelope=false`; показывать raw report; не закрывать итог как success.
- **Risk:** schema drift; prompt не выдаёт JSON; XSS/Markdown; ложный verdict.

### REV-03 — arbiter
- **Outcome:** третий арбитр `arbiter` (read_only:true, foreground, max_turns 8, output:findings) запускается только после двух разногласий; вердикт; не пишет; при неоднозначности — пауза/отчёт, после `ENG-01` — вопрос владельцу; не выдуманный вердикт.
- **Files:** `roles/local/arbiter.md`, `harness/src/harness/reviewer.py`/registry, `harness/tests/test_arbiter.py`.
- **Dependencies:** `REV-01`, `REV-02`.
- **Tests (NOT RUN):** `test_arbiter.py`; two disagreements; read-only; no write; ambiguous → pause/report; no auto-resolution.
- **Gate:** арбитр не запускается до работы; read-only; не даёт право писать; два разногласия → арбитр; иначе пауза/отчёт; вердикт не является разрешением писать.
- **Rollback:** `arbiter=false`; два разногласия → пауза/отчёт; не отправлять в v2.
- **Risk:** стоимость; model collusion; бесконечный цикл; ложный вердикт.

### REV-04 — review/result UI
- **Outcome:** карточка результата reviewer/arbiter: роль, verdict, findings, checked/not_checked, partial/aborted, ссылки; нет «зелёного» без ревью; `Stopped/Partial/Failed` отдельные чипы; findings-карточка (из `REV-02`) рендерится здесь безопасно, без XSS.
- **Files:** `renderer/cycle/components/FindingsCard.tsx` (new), `renderer/cycle/components/*`, `renderer/studio/*`, tests.
- **Dependencies:** `UI-03`, `REV-01`, `REV-02`.
- **Tests (NOT RUN):** UI card; truth table; no green without review; findings; partial; XSS/Markdown.
- **Gate:** итог не зелёный без ревью; findings видимы; partial/aborted честные; ссылки на файлы; card не XSS.
- **Rollback:** скрыть карточку; raw summary; `reviewer=false`.
- **Risk:** UI переоценивает verdict; потеря evidence; Markdown XSS.

---

## 8. Поток LIF — lifecycle (SCOPE: фазы 5/6)

### LIF-01 — close / before-quit (включает Tauri-часть бывшего SAF-07)
- **Outcome:** Electron `before-quit`/`window-all-closed` и Tauri `CloseRequested` + `RunEvent::ExitRequested` (guard `shutting_down`): единый shutdown budget **5000 мс** → запрет новых model calls → дождаться atomic write → checkpoint → kill process group (`SIGTERM→SIGKILL(-pgid)`, `detached:true` в Node, `process_group(0)` + `stderr_task.abort()` в Rust) **до** `app.exit(0)`; timeout → `crashed`, не «пауза»; закрытие не выдаёт себя за успех; свёрнутое окно не останавливает цикл; нет checkpoint → `crashed` warning; оба host.
- **Files:** `harness-app/src/main/index.ts`, `harness-app/src-tauri/src/*.rs`, `main/cycle/supervisor.ts`, `harness/tests/test_sidecar_lifecycle.py`, E2E `cycle-reload`.
- **Dependencies:** `SID-05`, `SAF-06`, `ENG-04`, `SEC-07` (Tauri close foundation).
- **Tests (NOT RUN):** `test_sidecar_lifecycle.py`; close smoke Electron/Tauri; SIGTERM; timeout; minimize keeps running; close without checkpoint → `crashed`; no-fake-pause.
- **Gate:** закрытие сохраняет checkpoint; нет checkpoint → `crashed` warning; различаются `paused` и `recovered after crash`; свёрнутое окно не останавливает; оба host; timeout не называется паузой.
- **Rollback:** `lifecycle_close=false`; ручной stop; Tauri host off.
- **Risk:** OS kill timing; quit race; Tauri handler; потеря шага; close без checkpoint выдан за pause.

### LIF-02 — resume / crash recovery
- **Outcome:** `Продолжить с шага N`; diff после checkpoint; crash warning; stale token recovery; resume только явный; нет дубля; `paused` ≠ `recovered after crash`; роль (безопасный default `"researcher"`, не `"lead"`), `role_sha256`, `permission_mode` и `allowed_tools` проверяются; checkpoint v1/v2/v3 читаются.
- **Files:** `cli.py`, `sidecar.py`, `main/cycle/registry.ts`, `renderer/cycle/components/RecoveryBanner.tsx`, tests.
- **Dependencies:** `SID-01`, `LIF-01`, `ENG-00`, `ROL-02`, `SAF-06`.
- **Tests (NOT RUN):** `test_sidecar_lifecycle.py`; kill -9; resume; diff; role mismatch; stale token; no duplicate.
- **Gate:** resume продолжает с N; нет дубля; предупреждение после crash; роль не подменяется fallback; terminal не выдуман; resume только по явному действию.
- **Rollback:** `resume=false`; только новый цикл; старые checkpoint читаются с предупреждением.
- **Risk:** потеря checkpoint; diff дорогой; stale registry; role file изменён; silent fallback.

### LIF-03 — deadline / until_stop / budget fuse
- **Outcome:** deadline 1–1440 минут или `until_stop`; после срока новые model calls/write не начинаются; запущенный локальный тест до 5 минут; `not_checked`; опциональный лимит; дедлайн не продлевается сам; жёсткий денежный/токенный предохранитель действует даже в `until_stop`; исчерпание — пауза/`partial:true`, не success.
- **Files:** `loop.py`, `sidecar.py`, `config.py`, `harness/tests/test_cycle_deadline.py`, UI start card.
- **Dependencies:** `SID-02`, `LIF-01`.
- **Tests (NOT RUN):** `test_cycle_deadline.py` fake clock; no new write after deadline; not_checked; no auto-extension; budget/token fuse exhaustion; until_stop without general limit.
- **Gate:** по сроку нет новых правок; непроверенное помечено; лимит не продлевается; until_stop без общего лимита, но provider/budget fuse действует; исчерпание не выдаётся за `finished`; простой не засчитывается как работа.
- **Rollback:** `deadline=false`; только `until_stop`; UI предупреждает; budget fuse не отключать в live.
- **Risk:** clock skew; долгие тесты; user confusion; provider limits; budget fuse обходится.

### LIF-04 — one cycle per project / registry reconcile / single instance
- **Outcome:** host `activeByFolder`; один активный цикл на folder; второй `cycle_active`; разные папки параллельно; restart reconcile; stale PID не убивается; `starting` резерв снимается при сбое; single-instance lock до создания окна; второй host не запускает второй registry.
- **Files:** `main/cycle/registry.ts`, `supervisor.ts`, `main/index.ts`, `harness/src/harness/cycle.py`, tests.
- **Dependencies:** `SID-01`, `SID-05`.
- **Tests (NOT RUN):** supervisor race; registry restart; two starts; different folders; stale PID; single-instance lock.
- **Gate:** один цикл на folder; restart восстанавливает; stale PID не убит; параллельность разных папок; второй экземпляр host не создаёт второй registry.
- **Rollback:** `cycles=off`; registry reset; ручной stop.
- **Risk:** stale registry; PID reuse; multi-instance; corrupted JSON; two hosts race.

### LIF-05 — global stop / stop all
- **Outcome:** межпапочный реестр; `↻ N` + список; `Стоп` из любой папки; `Стоп всех` с подтверждением; graceful → SIGTERM → SIGKILL; hard kill — `crashed`, не success; terminal каждому; чужие PID не убиваются.
- **Files:** `main/cycle/supervisor.ts`, `registry.ts`, `renderer/cycle/components/GlobalCycleRail.tsx`, `harness/tests/test_global_stop.py`, `harness-app/e2e/global-stop.spec.ts`.
- **Dependencies:** `LIF-04`, `UI-02` (fake rail), `SID-02`, `ENG-04`, `SEC-11`.
- **Tests (NOT RUN):** `test_global_stop.py`; `global-stop.spec.ts`; cross-folder; stop all; hard kill; wrong PID; terminal each.
- **Gate:** stop из другой папки; все циклы; нет success при SIGKILL; terminal event; registry очищается; `Стоп всех` требует подтверждения.
- **Rollback:** `global_stop=false`; per-cycle stop; UI скрывает `Стоп всех`.
- **Risk:** orphan process; kill wrong PID; UX overpromise; uninterruptible syscall.

### LIF-06 — provider retries / context / hooks
- **Outcome:** провайдер/API до 3 повторов с backoff + full jitter, затем `error` (`model_error`/`provider_circuit_open`); групповая микрокомпакция `keep-5` + `preservedSegment` + `prompt_too_long` (400/413) retry; 3-слойный промпт (`stable/context/volatile`); контур хуков на 12 событий (`1` B1 fail-closed / `2` per-`agent_id` lock / `5` `LIF-06`): `shell=False`, `env_clear()`, `killpg(-pgid)`, `5000 ms` close-budget для `Stop`/`SessionEnd`, per-`agent_id` cap `3` на `Stop`, exit `2` перекрывает JSON `allow`, `sha256` trust, повторная валидация `updated_input` (`secret_paths/N2` + `label`), `additional_context` через `redact()→_budget→<untrusted_content>`, HTTP-хуки — `D28`; повтор одинаковой ошибки блокирует шаг (`SID-02` `repeated-failure-guard`).
- **Files:** `loop.py`, `compaction.py`, `model.py`, `hooks.py`, `harness/tests/test_repeated_failure.py`, `test_hooks_lifecycle.py`.
- **Dependencies:** `SID-02` (sidecar `repeated-failure-guard`), `LIF-01`, `LIF-02`, `SEC-01`.
- **Tests (NOT RUN):** `test_repeated_failure.py`; `test_hooks_lifecycle.py`; retry/backoff; compaction; hook timeout/exit 2; no infinite loop; same error twice blocks step.
- **Gate:** одинаковая ошибка не повторяется бесконечно; контекст не теряет preserved; hook timeout/exit 2 не обходят hard floor; `error` не выдаётся за успех.
- **Rollback:** flags `retries/compaction/hooks_v2=false`; старое поведение; live writes off.
- **Risk:** provider variance; context loss; hook hang; HTTP-хуки (до `D28`).

### LIF-07 — budget-fuse & soft warning (SCOPE: 0.5 fake / 3–5 core)
- **Outcome:** учёт `root` + субагенты + `reviewer` перед каждым model call; `soft_warning_pct` (80% `budget.warning`, `role="status"`, кнопки `Стоп`/`Изменить лимит` через `limits.update`); 100% `budget_exceeded` (отмена детей, checkpoint, без `grace call`); `Not tracked` ≠ `estimated`, без тихого `Limits.steps` в `until_stop` (`D8`/`D11`/`D30`).
- **Files:** `loop.py`, `sidecar.py`, `limits.py`, `harness/tests/test_cycle_budget_fuse.py`, `harness-app/tests/ui/cycle-budget-warning.test.tsx`.
- **Dependencies:** `SID-02`, `SID-03`, `LIF-03`.
- **Tests (NOT RUN):** `test_cycle_budget_fuse.py`, `cycle-budget-warning.test.tsx`.
- **Gate:** на 100% ни одного дополнительного model call; `Not tracked` не подменяется оценкой.
- **Rollback:** обязательный fallback-лимит в `until_stop` (по `D30`).
- **Risk:** неучтённый расход детей/`reviewer`; `0.0` цена как бесплатная.

### LIF-08 — provider resilience, `diagnostics.bundle` & offline degradation (SCOPE: 3–5 core, 1 `SAF-08`, 4 `cycle.export`)
- **Outcome:** emergency `keep-5` (сохранение `stable`+`context`), backoff + full jitter, per-sidecar circuit breaker, non-sticky fallback без `0.0`-ловушки (`0.0` = `Not tracked`), `model_error`/`provider_circuit_open` → `state:"error"`, `models_used[]` только в `finished`/`stopped`/`cycle.status` (не на `step`), локальный endpoint в `app-data` (loopback-only без редиректов, `N5`); host-only `diagnostics.bundle` (`redact()` по `redaction-rules.json`, `0600`, без CLI path/секретов); `cycle.export` (ф.4 после `D4`, экранирование Markdown/HTML); офлайн-деградация с раздельными `EngineBadge` (`Fake core` | `Local engine`) и `Network: denied`.
- **Files:** `model.py`, `sidecar.py`, `diagnostics.py`, `harness-app/src/main/*`, `harness/tests/test_provider_resilience.py`, `test_diagnostic_bundle.py`, `test_cycle_export.py`, `test_offline_degradation.py`.
- **Dependencies:** `SAF-08`, `SEC-12` (`N5`), `SID-02`, `SID-04`, `LIF-06`.
- **Tests (NOT RUN):** `test_provider_resilience.py`, `test_diagnostic_bundle.py`, `bridge.test.ts::diagnostic_bundle_redacted_no_cli_path`, `test_cycle_export.py`, `test_offline_degradation.py`, `provider-failover.test.tsx`, `offline-degradation.test.tsx`.
- **Gate:** при сбое модели только `state:"error"`; бандл диагностики не содержит секретов/CLI path; `0.0` не маскируется под бесплатность.
- **Rollback:** отключить failover/`diagnostics.bundle`/`cycle.export` за флагами.
- **Risk:** sticky fallback; утечка секретов в bundle/export; неверный статус `stopped` при `model_error`.

---

## 9. Поток LATE — идеи / сервер / typed findings / board (SCOPE: фаза 6)

**Все пункты — v0.0.2, поздняя фаза. Не v2, не удалены, не отложены.** До реализации UI не выдаёт их за доступные.

### LATE-01 — ideas
- **Outcome:** read-only субагенты-исследователи идей в режиме «до стопа»; идеи только после завершения проверяемой работы; карточка идеи; реализация только после выбора владельца; при `Стоп` итог включает идеи и `not_checked`; нет auto-implementation.
- **Files:** `roles/local/idea-architect.md`, `loop.py`, `sidecar.py`, `renderer/cycle/components/IdeaCard.tsx` (new), `harness/tests/test_ideas.py`.
- **Dependencies:** `ROL-03`, `LIF-03`, `ENG-04`.
- **Tests (NOT RUN):** `test_ideas.py`; read-only; idea card; no auto-implementation; stop includes ideas/not_checked; ideas only after work.
- **Gate:** read-only; только после работы по цели; без выбора не реализуется; идеи с evidence; нет выдуманных фактов; stop включает not_checked.
- **Rollback:** `ideas=false`; `idea-architect` только вручную; UI скрывает автозапуск.
- **Risk:** scope creep; стоимость; выдуманные идеи; бесконечный цикл; ideas выданы за работу.

### LATE-02 — server mode
- **Outcome:** opt-in сервер; явный выбор и отдельное подтверждение передачи данных; не по умолчанию; не обходит права/снимок/ревью; сервер недоступен → нет старта/пауза; локальный fallback только по выбору; серверная запись без approval-канала запрещена (C6); `task.run` только серверный путь, не local fallback.
- **Files:** config, `sidecar.py`, `main/cycle/supervisor.ts`, UI start card/settings, `harness/tests/test_server_mode.py`.
- **Dependencies:** `SID-04`, `SID-08`, `LIF-01`, `SEC-01` (server approval), `SEC-10` (main confirmation), `SAF-01`, `SAF-02`, `SAF-04`, `ROL-03`, `REV-01`.
- **Tests (NOT RUN):** `test_server_mode.py`; explicit confirm; rights/snapshot/review not bypassed; unavailable; no auto fallback; server write denied without approval; local send still no SSH.
- **Gate:** default local; подтверждение явное; права/снимок/ревью сохранены; нет тихого fallback; серверная запись не идёт при отсутствии approval; `task.run` не становится local path.
- **Rollback:** `server_mode=false`; локальный режим; UI скрывает сервер; серверные записи выключены.
- **Risk:** утечка данных; auth; стоимость; remote divergence; server writes без approval (C6); silent fallback.

### LATE-03 — typed findings
- **Outcome:** типизированный `findings` в action/schema вместо строки; JSON-schema; обратная совместимость со строкой `finish.report`; битый JSON → `unparsed`; тот же UI; миграция без потери.
- **Files:** `actions.py`, `findings.py`, schema, `harness/tests/test_findings_typed.py`.
- **Dependencies:** `REV-02`, `ROL-04`.
- **Tests (NOT RUN):** `test_findings_typed.py`; schema; backward compat; invalid; UI; mixed old/new findings.
- **Gate:** schema валидирует; старый строковый формат читается; битый не success; миграция без потери; UI не рендерит XSS.
- **Rollback:** `findings_typed=false`; строковый `finish.report`; parser остаётся.
- **Risk:** сломать промпты; schema complexity; backward incompatibility.

### LATE-04 — board / narrator (only with consumer)
- **Outcome:** append-only `board.jsonl`, `seq`, cursors, `mentions_only`; narrator read-only ≤64 KiB; board не даёт прав; UI не появляется без потребителя; если потребителя нет — пункт остаётся `NOT STARTED`, не вырезается.
- **Files:** `harness/src/harness/board.py` (new), `sidecar.py`, `renderer/cycle/components/Narrator*` (new, only with consumer), `harness/tests/test_board_narrator.py`.
- **Dependencies:** `SID-02`, `ROL-03`, явное решение «есть потребитель» (owner-gate D23).
- **Tests (NOT RUN):** `test_board_narrator.py` — только при потребителе; append-only; seq; cursors; mentions; redaction; no rights; narrator limit.
- **Gate:** append-only; monotonic seq; cursor resume без дублей; board не даёт write; narrator ≤64 KiB; UI только при потребителе; board не повышает права.
- **Rollback:** board-файл не создаётся; `board_narrator=false`; UI скрыт.
- **Risk:** нет потребителя (scope creep); утечка секретов; cursor bug; лишний UI; board как команда.

---

## 10. Поток ACC/DOC — acceptance / license / docs (SCOPE: фазы 0/7)

### ACC-01 — full acceptance run + evidence
- **Outcome:** прогнать typecheck, Vitest, build, Chromium E2E, smoke WebKitGTK (если доступен), pytest; evidence-файл на suite с commit/env/command/exit/passed/failed/skipped; каждый инвариант §15 либо подтверждён логом, либо `NOT RUN`; никаких «зелёных» без terminal; `skipped` не считается `passed`; известные ограничения перечислены.
- **Files:** `docs/sqwidix-v0.0.2/core/evidence/YYYY-MM-DD/*.md` (new), test configs, `harness-app/playwright.config.ts`, `harness/pyproject.toml`.
- **Dependencies:** *Core acceptance (фазы 0.5–5):* все `SEC/SAF/SID/UI/ROL/REV-01..02,04/LIF-01..04,06` items. *Late-phase (фаза 6):* `ENG-01..05`, `REV-03`, `LIF-05`, `LATE-01..04` — не блокируют core acceptance фаз `0.5–5`; при отсутствии/отказе от потребителя для `LATE-04` фиксируются как `NOT RUN` (не `passed`).
- **Notes:** `DOC-01` baseline — отдельный phase-0 gate, не dependency; `DOC-01` final re-check идёт после `ACC-03`.
- **Tests (NOT RUN):** все канонические suites; no-network guard; truth table; close/resume; local send; evidence.
- **Gate:** evidence с commit/env/exit/counts; ни одного success без terminal `finished partial:false`; skipped ≠ passed; известные ограничения перечислены; Tauri parity не заявлена без теста.
- **Rollback:** только отчёт; feature flags оставить выключенными; ничего не публиковать.
- **Risk:** CI не запускает pytest/E2E/license; flaky; время; окружение без Tauri/WebKitGTK; evidence неполный.

### ACC-02 — license / notices / rights / clean-room
- **Outcome:** `harness-app/LICENSE` (AGPL-3.0-or-later) и `backend/LICENSE` (или явное решение не распространять); `Cargo.toml` license; NOTICE/THIRD_PARTY_NOTICES; `roles/*.md` — quarantine/reference; `roles/local` — provenance; hoplite — только clean-room; deepseek-harness — notice; нет секретов.
- **Files:** `harness-app/LICENSE`, `backend/LICENSE`, `harness-app/src-tauri/Cargo.toml`, `NOTICE`/`THIRD_PARTY_NOTICES`, `roles/local/manifest.json`, `harness/tests/test_license_notice.py`.
- **Dependencies:** `ROL-01`, `ACC-01`, `SEC-07` (Cargo metadata).
- **Tests (NOT RUN):** `test_license_notice.py`; license scan; server-role quarantine; local provenance; clean-room record; Cargo/package metadata.
- **Gate:** все источники записаны; серверные промпты не опубликованы как MIT; hoplite не скопирован; AGPL obligations; owner/legal approval; лицензия локальных промптов подтверждена (D21).
- **Rollback:** не публиковать; quarantine; убрать спорные ассеты; релиз без них.
- **Risk:** юридический; отсутствующий LICENSE; provenance gap; смешение MIT/AGPL.

### ACC-03 — docs / flags / release instructions
- **Outcome:** README/PLAN/FUNCTIONAL/ARCHITECTURE/DECISIONS/SUBAGENTS статусы обновлены без «это уже есть»; feature flags `cycles=off|fake|real`, `ask_user`, `stage`, `interrupt`, `steer`, `checkpoint_on_write`, `cycle_ledger`, `sidecar`, `local_roles`, `reviewer`, `arbiter`, `global_stop`, `ideas`, `server_mode`, `findings_typed`, `board_narrator`; инструкция включения; known limitations; defaults флагов — owner-gate D24.
- **Files:** `docs/sqwidix-v0.0.2/*.md`, `core/*.md`, config, release notes.
- **Dependencies:** `ACC-01`, `ACC-02`.
- **Tests (NOT RUN):** docs review; flag-matrix tests; no-overclaim scan; phase-matrix cross-check.
- **Gate:** docs соответствуют evidence; ни одна поздняя функция не выдана за готовую; flags по умолчанию safe; rollback-инструкция; фазы только из `SCOPE.md §1`.
- **Rollback:** вернуть docs; flags off; не публиковать.
- **Risk:** doc drift; feature-flag matrix; user включает раньше gate.

### ACC-04 — CI acceptance job
- **Outcome:** отдельный acceptance job: pytest, Playwright, sidecar protocol, license/notice, no-network guard; release workflow не считается доказательством, пока job не добавлен; loopback only; без реальных ключей; Tauri/WebKitGTK — если доступны, иначе явный `NOT RUN`.
- **Files:** `.github/workflows/*.yml`, `harness-app/playwright.config.ts`, test configs.
- **Dependencies:** `ACC-01`, `ACC-02`.
- **Tests (NOT RUN):** CI run; license scan; no-network; protocol; sidecar; evidence artifact.
- **Gate:** все suites в CI; нет секретов; loopback; evidence артефакт; release workflow не выдаётся за acceptance.
- **Rollback:** отключить job; ручная приёмка с evidence; не выдавать release workflow за acceptance.
- **Risk:** стоимость CI; Tauri/WebKitGTK недоступны; flaky E2E; секреты в логах.

### DOC-01 — phase matrix / docs consistency
- **Outcome:** единая phase matrix только из `SCOPE.md §1`; README/DESIGN/PLAN/ACCEPTANCE/ENGINE-PLAN/BACKLOG не вводят другие фазы для 0.5/2/3/4; проверка относительных ссылок, fences, aliases `cycleId/questionId/optionIndex/interrupted/type` и запрета формулировок «уже реализовано»; pre-Phase-3 синхронизация `PROTOCOL.md` и `bridge-contract.json` (`plan.*`/`waiting_plan`/`budget.*`/`verification_policy`/`evidence[]`/`not_checked[]`/`verification_failed`/`findings.triage`/`provider.*`/`usage`/`models_used[]`/`diagnostics.bundle`/`cycle.export`/`mcp.testConnection`, и `6 late` `arbiter.*`/`target_write_seq`), а также унификация `READ_ONLY_TOOLS`, безопасного `STEER_HEADER` (без сырого diff), однопроходной slash-подстановки, raw-bytes `sha256` в `ReadTracker` и пути `cycles/<folder_token>/<cycle_id>/` в `ARCHITECTURE.md`; CI/lint или ручной checklist с evidence; baseline — phase 0, final re-check — после `ACC-03`.
- **Files:** `docs/sqwidix-v0.0.2/**/*.md`, `scripts/check-docs.*` (new; имя подтвердить), acceptance checklist.
- **Dependencies:** `SCOPE.md §1` как источник; baseline не зависит от кода (расширения `PROTOCOL.md` обязательны до старта фазы 3 / `SID-03`). Final re-check — `ACC-03`. Отдельного `docs-contract` item нет; не выдумывать.
- **Tests (NOT RUN):** `scripts/check-docs` (relative links, code fences, phase IDs, banned phrases, alias allowlist) — статус `NOT RUN`; ручной проход по `PLAN.md §Test manifest`; phase-matrix cross-check.
- **Gate:** нет второго набора фаз; 0.5 включает fake question/stage/interrupt/global stop; ссылки валидны; aliases только на входе host; ни одного «реализовано» без evidence; backlog-потоки не названы фазами.
- **Rollback:** вернуть docs; CI-check отключить, но не выдавать за пройденный.
- **Risk:** ручные правки расходятся; alias-таблица устаревает; docs-only PR без теста; baseline пропущен и «фазы» снова размножились.

---

## 11. Live-write gate (обязательный чек-лист)

Gate делится на **Phase-1 safety gate** (разрешает temp/safe-core и закрывает базу B1–B7) и **Pre-real-cycle gate** (обязателен перед включением `cycles=real` в фазах 3–6). Перед первой реальной записью в пользовательскую папку соответствующие пункты должны быть закрыты evidence:

| # | Условие | Контур gate | Item | Status |
|---|---|---|---|---|
| 1 | `never`/unknown fail-closed; explicit mode; `PreToolUse`/`hooks.py`; server path без approval запрещён | Phase-1 | `SEC-01` | `NOT STARTED` |
| 2 | secret-path deny + atomic write + snapshot exclusions (`dir_fd`, `st_nlink==1`, `NFKC`) | Phase-1 | `SEC-08`, `SEC-02`, `SAF-02`, `SAF-01` | `NOT STARTED` |
| 3 | grant без folder невозможен; `ContractError.category`; `{workspace}` | Phase-1 (34 ops) / Phase-3 (`cycle.*`) | `SEC-03`, `SID-04` | `NOT STARTED` |
| 4 | нет cli/stderr/env в renderer; `stdin` params; `redaction-rules.json` + `SAF-08` `export_session_markdown` | Phase-1 | `SEC-04`, `SAF-08` | `NOT STARTED` |
| 5 | stop child + `aborted`/`effect` + child limits | Phase-2 (`SEC-05`) / Phase-6 (`ENG-04`) | `SEC-05`, `ENG-04` | `NOT STARTED` |
| 6 | permission enum + matrix (`READ_ONLY_TOOLS` без MCP) | Phase-1 | `SEC-06`, `SAF-04` | `NOT STARTED` |
| 7 | Tauri foundation (`contract-rules.json`, surface, close-foundation, license) + `cycle.*` parity + close UX | Phase-1 (`SEC-07`) / Phase-3 (`SID-04`) / Phase-5 (`LIF-01`) | `SEC-07`, `SID-04`, `LIF-01` | `NOT STARTED` |
| 8 | snapshot/atomic/rollback/network-gate/permissions tests | Phase-1 | `SAF-01`…`SAF-05` | `NOT RUN` |
| 9 | evidence: commit/env/command/passed/failed/skipped | Phase-1 / Core acceptance | `ACC-01` | `NOT RUN` |
| 10 | `cycles=real` выключен до ручного включения | Release | `ACC-03` | `NOT STARTED` |
| 11 | N1: единый secret-deny list во всех слоях (`read`/`search`/`code_search`/`write`/`patch`) | Phase-1 | `SEC-08` | `NOT STARTED` |
| 12 | N2: `.git`/CLI-конфиги не пишутся | Phase-1 | `SEC-09` | `NOT STARTED` |
| 13 | N3: main-side confirmation для mutation (вкл. `Settings → Model` fallback/endpoint) | Phase-1 (34 ops + Model) / Phase-3 (`cycle.stopAll`/`roles.save`/`cycle.rollback`) | `SEC-10` | `NOT STARTED` |
| 14 | N4: `stream.stop` реально убивает child (`detached:true`/`process_group(0)`) | Phase-1 | `SEC-11` | `NOT STARTED` |
| 15 | N5: SSRF/redirect/rebinding + `skills_marketplace`/`skills_kb`/Playwright + network-gate | Phase-1 | `SEC-12` | `NOT STARTED` |
| 16 | N6: Tauri surface не шире Electron (`withGlobalTauri:false`, `init-bridge`) | Phase-1 | `SEC-07` | `NOT STARTED` |
| 17 | N7: `TurnCheckpointStore` containment | Phase-1 | `SEC-14` | `NOT STARTED` |
| 18 | server mode: явное подтверждение + approval-канал; иначе записи запрещены | Phase-6 | `LATE-02`, `SEC-01` | `NOT STARTED` |

Любой неотмеченный пункт Phase-1 = live writes запрещены; без Pre-real-cycle = `cycles=real` запрещён. Расширения `SKILL.md`/`MCP`/`Project Memory`/`VerificationRunner`/`diagnostics.bundle` (фазы 2.5–5) **не блокируют** Phase-1 safety gate — в фазе 1 закрываются только их security-примитивы (`SEC-*`/`SAF-*`).

---

## 12. Owner-decision gates (`D1–D31` закрыты владельцем 2026-12-01)

| ID | Решение владельца (зафиксировано 2026-12-01) | Фаза | Влияет на | Status |
|---|---|---|---|---|
| D1 | строгие исключения снимка (`.env*`, ключи, `.git`, `node_modules`, кэши, symlinks, `.gitignore`; секреты никогда не в снимке) | 1 | `SAF-01` | `RESOLVED (2026-12-01)` |
| D2 | лимит снимка `512 MiB` / `5000` файлов; `ENOSPC`/превышение → fail-closed до правки | 1 | `SAF-01` | `RESOLVED (2026-12-01)` |
| D3 | срок хранения: 5 последних циклов или 7 дней; итоговые отчёты — до ручной очистки | 1 | `SAF-01`, `ACC-01` | `RESOLVED (2026-12-01)` |
| D4 | `cycle.export`: `markdown` (default) + `json`, через нативный Save-диалог (или `.harness/cycles/<id>/report.md`) | 4/7 | `UI-03`, `UI-11`, `REV-04`, `LIF-08` | `RESOLVED (2026-12-01)` |
| D5 | уведомления: in-app всегда + системные OS только когда окно в фоне / не в фокусе | 0.5 | `ENG-01`, `UI-02` | `RESOLVED (2026-12-01)` |
| D6 | транспорт desktop: единый долгоживущий `harness sidecar` duplex stdio JSONL без `commands.jsonl` spool | 3 | `SID-02`, `SID-07` | `FIXED-BY-DESIGN` (`ENGINE-PLAN.md §15.3`) |
| D7 | серверный режим: строго opt-in на хост пользователя с подтверждением и без `.env`/ключей | 6 | `LATE-02` | `RESOLVED (2026-12-01)` |
| D8 | `soft_warning_pct = 80%`; пользовательские лимиты (минуты/шаги/токены) в LaunchCard/Settings (см. `D30`) | 5 | `LIF-03`, `LIF-07` | `RESOLVED (2026-12-01)` |
| D9 | глобальный `Стоп` (`↻ N`): бейдж в header/рейле с выпадающим списком циклов + `Ctrl+K` | 0.5 | `LIF-05`, `UI-02` | `RESOLVED (2026-12-01)` |
| D10 | переименование внутреннего кода/пакетов `harness → sqwidix` после приёмки фазы 7 | 7 | вне backlog | `RESOLVED (2026-12-01)` |
| D11 | стоимость `reviewer`/`arbiter` учитывается в `Usage & Cost` и `budget fuse` с отдельной строкой детализации | 4/6 | `REV-01`, `REV-03`, `LIF-07` | `RESOLVED (2026-12-01)` |
| D12 | конфликт двух циклов в папке → блок `cycle_active` + «Перейти к активному» / «Остановить активный» | 2 | `LIF-04` | `RESOLVED (2026-12-01)` |
| D13 | отдельный `roles/local/manifest.json` (серверный `roles/manifest.json` в quarantine) | 2.5 | `ROL-01`, `ROL-02` | `RESOLVED (2026-12-01)` |
| D14 | вся сеть (`web_*`/`browser_*`/`mcp/http`/`skills_marketplace`) — default-deny с 4-scope (`once\|session\|project\|deny`) | 1 | `SEC-12`, `SAF-05` | `RESOLVED (2026-12-01)` |
| D15 | при `stop(interrupt)` safe point / `stop.deferred` имеет приоритет над `effect:unknown` | 6 | `SEC-05`, `ENG-04` | `RESOLVED (2026-12-01)` |
| D16 | имена stage-действий: `stage_start`/`stage_finish` | 6 | `ENG-02` | `FIXED-BY-DESIGN` (`PROTOCOL.md §8`) |
| D17 | per-child `Stop subagent` входит в позднюю фазу 6 (в 0.5 fake-кнопка) | 6 | `SEC-05`, `ROL-06` | `RESOLVED (2026-12-01)` |
| D18 | `max_turns` hard cap `16`; `implementer 12`, `arbiter 8`, фоновый default `4` | 2 | `ROL-03`, `ROL-06` | `RESOLVED (2026-12-01)` |
| D19 | `AGENTS.md` лимит `16 KiB` с детерминированным усечением и предупреждением в `<untrusted_content>` | 2.5 | `ROL-03` | `RESOLVED (2026-12-01)` |
| D20 | starter-роли read-only; редактирование только через `Duplicate` | 0.5 | `ROL-05` | `RESOLVED (2026-12-01)` |
| D21 | лицензия новых локальных промптов `roles/local/*.md` — `MIT` | 2.5 / 7 | `ROL-01`, `ACC-02` | `RESOLVED (2026-12-01)` |
| D22 | `allow_project` хранится в app-data по `folder_token`, TTL `7 дней` + ручной отзыв | 1 / 4 | `UI-05` | `RESOLVED (2026-12-01)` |
| D23 | `board/narrator` остаётся `NOT STARTED` в фазе 6 до появления потребителя | 6 | `LATE-04` | `RESOLVED (2026-12-01)` |
| D24 | дефолты feature flags после acceptance — `opt-in` до стабильного soak | 7 | `ACC-03` | `RESOLVED (2026-12-01)` |
| D25 | серверный `allow_write` запрещён до фазы 6 (`LATE-02`) | 1 | `SEC-01`, `LATE-02` | `RESOLVED (2026-12-01)` |
| D26 | в фазе 1 закрывается Tauri `SEC-07` foundation (`contract-rules.json`, `init-bridge`, `withGlobalTauri:false`, close, license); `cycle.*` parity — в фазе 3 (`SID-04`) | 1 / 3 | `SEC-07`, `SID-04` | `RESOLVED (2026-12-01)` |
| D27 | фаза 0.5: (a) durable store для threads/pins/drafts/follow-up; (b) default `role: implementer` (пресеты переопределяют); (c) кнопки этапа `Принять/Вернуть` в 0.5 fake, скрыты в real engine до фазы 6 (`stage-RPC`) | 0.5 | `UI-04`, `UI-02`, `UI-08`, `UI-10` | `RESOLVED (2026-12-01)` |
| D28 | HTTP-хуки **запрещены** в v0.0.2 | 5 | `LIF-06` | `RESOLVED (2026-12-01)` |
| D29 | MCP-вызовы **запрещены** в `read_only`, `waiting_plan` и `read_only`-субагентах | 3–4 | `EXT-03`, `SEC-06` | `RESOLVED (2026-12-01)` |
| D30 | при `usage = Not tracked` в `until_stop` обязателен fallback-лимит `100` шагов / `60` минут | 3–5 | `LIF-07`, `LIF-03` | `RESOLVED (2026-12-01)` |
| D31 | `Project Memory` (`facts.json`): авто-запись `OFF` (opt-in в `Settings → Data`), лимит `200` фактов на папку | 3–4 | `EXT-04` | `RESOLVED (2026-12-01)` |

Все `D1–D31` закрыты; открытых решений владельца, блокирующих `go` на фазу 0.5 или фазу 1, нет. Код-блокеры `B1–B7` / `N1–N7` остаются `OPEN`, work items — `NOT STARTED`, тесты — `NOT RUN`. Архитектурные детали для `PROTOCOL.md` и смежных документов синхронизированы в `DOC-01` (авто-скрипт `scripts/check-docs` — `NOT RUN`).

---

## 13. Canonical test index (все — NOT RUN)

| Test | Item |
|---|---|
| `harness-app/tests/ui/cycle-start-gate.test.tsx`; `e2e/cycle-start-gate.spec.ts` | `UI-02` |
| `harness-app/tests/fake-core/fake-core.test.ts`; `e2e/cycle-fake.spec.ts` | `UI-01` |
| `harness/tests/test_fake_core_no_write.py` | `UI-01` |
| `harness-app/tests/ui/cycle-persistence.test.tsx`; `e2e/cycle-reload.spec.ts` | `UI-04` |
| `harness-app/tests/ui/cycle-global-rail.test.tsx`; fake `global-stop` | `UI-02` (бывший `UI-06`) |
| `harness-app/tests/ui/studio-settings.test.tsx`; `e2e/cycle-a11y-keyboard.spec.ts`; `e2e/cycle-en-ru.spec.ts`; `e2e/cycle-narrow.spec.ts` | `UI-02` |
| `harness/tests/test_cycle_snapshot.py` | `SAF-01` |
| `harness/tests/test_atomic_write.py` | `SAF-02`, `SEC-02` |
| `harness/tests/test_cycle_rollback_conflicts.py` | `SAF-03`, `SID-04` |
| `harness/tests/test_permissions_matrix.py` (вкл. `PreToolUse`, `hooks.py` fail-closed) | `SAF-04`, `SEC-01`, `SEC-06` |
| `harness-app/tests/ui/cycle-permissions.test.tsx` (alias `permission-selector.test.tsx`) | `SEC-06`, `UI-05` |
| `harness/tests/test_network_gate.py` (default-deny + redirect/rebinding/marketplace/kb); `e2e/cycle-network-block.spec.ts` (E2E-06) | `SAF-05`, `SEC-12` |
| `harness/tests/test_secret_paths.py` (alias `test_secret_path_deny.py`); `harness-app/tests/secret-paths.test.ts` | `SEC-02`, `SEC-08`, `SEC-09` |
| `harness/tests/test_desktop_bridge_protocol.py` | `SEC-03`, `SEC-07`, `SID-04` |
| `harness/tests/test_desktop_bridge_protocol.py::test_electron_tauri_parity`; `harness-app/tests/bridge-parity.test.ts`; `harness-app/src-tauri/tests/parity.rs` | `SEC-07`, `SID-04` (бывший `SID-06`) |
| `harness/tests/test_desktop_bridge_protocol.py::test_tauri_renderer_surface_parity`; `harness-app/tests/tauri-surface-parity.test.ts` | `SEC-07` (бывший `SEC-13`) |
| `harness/tests/test_desktop_bridge_protocol.py::test_stream_stop_kills_child`; `harness-app/tests/stream-stop.test.ts` | `SEC-11` |
| `harness/tests/test_rollback_path_traversal_rejected.py`; `test_snapshot_wired_to_loop` | `SEC-14` |
| `harness/tests/test_local_send_no_ssh.py`; `e2e/cycle-local-send-no-ssh.spec.ts` (E2E-13) | `SID-08` |
| `harness/tests/test_protocol_contract.py`; `harness-app/tests/protocol-contract.test.ts`; `fixtures/protocol/aliases.jsonl` | `SID-03` |
| `harness/tests/test_protocol_contract.py::test_terminal_truth_table`; `harness-app/tests/ui/cycle-terminal-truth.test.tsx` | `SID-09` |
| `harness-app/tests/bridge.test.ts::mutation_requires_main_side_confirmation`; `cycle_diff_and_rollback_guard`; `cycle.stopAll`/`roles.save`/`--yes` cases | `SEC-10`, `SID-04` |
| `harness/tests/test_cycle_registry.py`; `test_event_ledger.py` | `SID-01` |
| `harness/tests/test_steer_queue.py`; `test_sidecar_steer.py` | `ENG-03`, `SID-02` |
| `harness/tests/test_max_turns.py` | `ROL-03` |
| `harness/tests/test_max_children_per_batch.py` | `SEC-05` (бывший `ENG-06`) |
| `harness/tests/test_stop_no_child_leak.py`; `test_stop_interrupt.py::test_stop_does_not_leave_child_running` | `SEC-05` |
| `harness/tests/test_stop_interrupt.py`; `test_cooperative_cancel.py` | `ENG-04`, `SEC-05` |
| `harness/tests/test_subagent_registry.py` | `ROL-01`, `ROL-02` |
| `harness/tests/test_subagent_behavior.py`; `harness/tests/fixtures/local_roles/known_bug` (вкл. `clean_repo`) | `ROL-03`, `ROL-04` |
| `harness/tests/test_sidecar_protocol.py`; `::test_stop_graceful_checkpoint` | `SID-02` |
| `harness/tests/test_cli_cycle.py` (`harness sidecar --json --config ...`) | `SID-07` |
| `harness-app/tests/ui/cycle-status.test.tsx`; `e2e/cycle-stop.spec.ts`; `e2e/cycle-result-export.spec.ts` (E2E-10); `cycle-terminal-truth.test.tsx` | `UI-03` |
| `harness-app/tests/ui/cycle-approval.test.tsx`; `e2e/cycle-approval.spec.ts` (E2E-12) | `UI-05` |
| `harness-app/tests/ui/findings-card.test.tsx` (`FindingsCard.tsx`) | `REV-04` |
| `harness-app/tests/security.test.ts`; `e2e/cycle-security.spec.ts` (alias `cycle-renderer-no-process.spec.ts`, E2E-09) | `UI-07` |
| `harness/tests/test_findings.py`; `test_subagent_behavior.py` findings cases | `REV-02` |
| `harness/tests/test_reviewer_context.py` | `REV-01` |
| `harness/tests/test_arbiter.py` | `REV-03` |
| `harness/tests/test_cycle_deadline.py` | `LIF-03` |
| `harness/tests/test_sidecar_lifecycle.py`; `e2e/cycle-reload.spec.ts` | `LIF-01`, `LIF-02` |
| `harness/tests/test_ask_user_contract.py`; `test_ask_user_queue.py` | `ENG-01` |
| `harness/tests/test_stage_events.py` | `ENG-02` |
| `harness/tests/test_resume.py`; `test_server_children_recovery.py` (v3 accepted/v9 rejected) | `SAF-06`, `ENG-00`, `ENG-02`, `ENG-05` |
| `harness/tests/test_checkpoint_on_write.py` | `ENG-05` |
| `harness/tests/test_global_stop.py`; `e2e/global-stop.spec.ts` | `LIF-05` |
| `harness/tests/test_ideas.py` | `LATE-01` |
| `harness/tests/test_server_mode.py` | `LATE-02` |
| `harness/tests/test_findings_typed.py` | `LATE-03` |
| `harness/tests/test_board_narrator.py` (only with consumer) | `LATE-04` |
| `harness/tests/test_redaction.py` | `SAF-08` |
| `harness/tests/test_license_notice.py` | `ACC-02` |
| `harness/tests/test_repeated_failure.py` | `SID-02`, `LIF-06` |
| `harness/tests/test_cycle_integration.py` | `ACC-01` |
| `harness-app/tests/ui/cycle-presets.test.tsx` | `UI-08` |
| `harness-app/tests/ui/cycle-plan-before-edit.test.tsx`; `harness/tests/test_plan_before_edit_readonly.py` | `UI-09`, `SID-02` |
| `harness-app/tests/ui/cycle-followup-queue.test.tsx` | `UI-10` |
| `harness-app/tests/ui/cycle-budget-warning.test.tsx`; `harness/tests/test_cycle_budget_fuse.py` | `LIF-07` |
| `harness/tests/test_verification_loop.py`; `harness-app/tests/ui/cycle-status.test.tsx::verification_classification_chips` | `SID-10` |
| `harness/tests/test_tool_passport_and_scheduler.py` | `SID-11` |
| `harness/tests/test_skills_progressive.py`; `harness-app/tests/ui/settings-skills.test.tsx`; `test_network_gate.py::test_skills_marketplace_ssrf_blocked` | `EXT-01`, `UI-12`, `SEC-12` |
| `harness/tests/test_hooks_lifecycle.py`; `harness-app/tests/ui/settings-hooks.test.tsx` | `LIF-06`, `UI-12` |
| `harness/tests/test_project_commands.py`; `harness-app/tests/ui/slash-commands.test.tsx`; `e2e/cycle-commands.spec.ts` | `EXT-02` |
| `harness/tests/test_mcp_safety.py`; `harness-app/tests/ui/settings-mcp.test.tsx` | `EXT-03`, `UI-12` |
| `harness/tests/test_project_memory.py`; `harness-app/tests/ui/settings-data-memory.test.tsx` | `EXT-04`, `UI-12` |
| `harness/tests/test_role_router.py`; `harness/tests/test_roles_eval_benchmark.py`; `harness-app/tests/ui/cycle-role-router.test.tsx` | `ROL-07` |
| `harness-app/tests/ui/cycle-diff-hunk-comments.test.tsx`; `e2e/cycle-diff-steer.spec.ts` | `UI-11` |
| `harness-app/tests/ui/cycle-rewind-timeline.test.tsx` | `UI-11` |
| `harness-app/tests/ui/cycle-tool-folding.test.tsx`; `harness-app/tests/ui/cycle-subagents.test.tsx` | `UI-11` |
| `harness-app/tests/ui/command-palette-cycle.test.tsx` | `UI-11` |
| `harness-app/tests/ui/cycle-usage-panel.test.tsx` | `UI-11` |
| `harness/tests/test_provider_resilience.py`; `harness-app/tests/ui/provider-failover.test.tsx` | `LIF-08` |
| `harness/tests/test_diagnostic_bundle.py`; `harness-app/tests/bridge.test.ts::diagnostic_bundle_redacted_no_cli_path`; `harness/tests/test_cycle_export.py` | `LIF-08`, `UI-11` |
| `harness/tests/test_offline_degradation.py`; `harness-app/tests/ui/offline-degradation.test.tsx`; `harness-app/tests/ui/multiproject-rail.test.tsx` | `UI-12`, `LIF-08` |
| `scripts/check-docs` (relative links, fences, phase IDs, aliases, banned phrases) | `DOC-01` |

---

## 14. Definition of Done (для любого item)

1. Код в репозитории и канонический тест из `PLAN.md §Test manifest`.
2. Тест **запущен** на зафиксированном коммите; evidence по `ACCEPTANCE-PLAN.md §3.2`.
3. Нет регрессий: JEV, server steer, handoff, SQLiteSession, server children, старые 34 bridge-операции.
4. Документ обновлён без формулировок «это уже есть»; статус в этом backlog меняется только вместе с evidence.
5. Для UI — jsdom + Chromium (или manual Tauri/Electron для оконного поведения); jsdom не доказательство визуала.
6. Для late-phase — явная пометка «v0.0.2, поздняя фаза»; не v2 и не удалено.
7. Для security — негативный кейс обхода и отсутствие секретов/ключей в evidence; item закрывается только с коммитом и логом, а статус меняется только через evidence.
8. Для Tauri — parity-тест Electron↔Tauri; без него Tauri не называется готовым.
9. Для local send — статический и E2E-кейс: нет SSH/`task.run`/`--detach`; серверный путь только явный.
10. Для terminal — `completed` только при `finished partial:false, stop_reason:"finish"`; skipped/deferred не выдаются за passed.

## 15. Out of scope / owner-gated

Не входят в этот backlog без отдельного `go` владельца: переименование папки/пакета/продукта (`D10`), публикация/установка AppImage, коммиты/push/релиз, SSH/`task.run`/удалённый рой как локальный путь, marketplace/plugins, общий supervisor-daemon, полный branch-scheduler для `ask_user`, board/narrator без потребителя, серверные записи без approval-канала. Все они — `NOT STARTED`; их отсутствие не отменяет поздние пункты v0.0.2. Локальная отправка без SSH/`task.run` — наоборот, входит в scope (`SID-08`).
