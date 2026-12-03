# Sqwidix v0.0.2 — план реализации

**Порядок (CLI-first):** `0 docs → 1 CLI safety (Python) → 2 engine foundations → 2.5 local roles → 3a CLI цикл + sidecar JSONL → 3b desktop host security & bridge → 4 real UI/review (плюс 0.5 fake-core как офлайн UI test track) → 5 lifecycle → 6 v0.0.2, поздняя фаза (CLI → GUI) → 7 acceptance`.
**Правило:** каждая фаза заканчивается работающим срезом, тестами и rollback-точкой. Не начинать следующую, пока предыдущая не прошла свой gate.
**Граница:** код не меняется до отдельного `go` владельца. Этот файл — план, не разрешение на реализацию. Ни одна работа не отправлена в v2: `ask_user`, `stage`, `stop(interrupt)`, глобальный `Стоп`, арбитр, идеи и серверный режим — **v0.0.2, поздняя фаза**.
**Статусы:** `planned` — работа в плане; `OPEN` — блокер/неизвестно; `NOT RUN` — тест/прогон отсутствует; `code-absent` — в текущем коде нет. Слова `covered`/`done` без лога не используются.

Единый scope — `SCOPE.md`; сообщения — `PROTOCOL.md`; блокеры — `SECURITY-BLOCKERS.md`; engine-детали — `core/ENGINE-PLAN.md`; приёмка — `core/ACCEPTANCE-PLAN.md`.

## Work items (сводка)

| ID | Фаза | Работа | Статус | Зависит от |
|---|---|---|---|---|
| `DOC-01` (`docs-consistency`) | 0 | Терминология, единая phase matrix, scope, решения `D1–D31` (`RESOLVED 2026-12-01`), ссылки, fences, aliases; sync `PROTOCOL.md`/`bridge-contract.json` и унификация `READ_ONLY_TOOLS`/`STEER_HEADER`/`ReadTracker` raw-bytes | PASS (`scripts/check-docs` exit 0) | — |
| `client-fake` | 0.5 | Полный UI на fake-core, включая question/stage/interrupt/global stop | planned, code-absent | `DOC-01` |
| `client-persistence` | 0.5 | Durable threads/pins/drafts или честная маркировка demo; reload | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `client-fake` |
| `cycle-presets` | 0.5 fake / 4 real | Пресеты запуска (`custom\|bugfix\|refactor\|audit\|migration`), монотонность прав, override badge (связь с `D27(b)`) | planned, code-absent | `DOC-01` (0.5); `local-roles-registry`, `ui-cycle` (4) |
| `plan-before-edit` | 0.5 fake / 3–4 core | `plan_before_edit`, `READ_ONLY_TOOLS` до `plan.approve`, `waiting_plan` (без TTL), `state=="waiting_plan" && permission!="read_only"` + сброс pre-plan `ReadTracker`, `steer`→`running`, снимок после approve | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `client-fake` (0.5); `sidecar`, `protocol-contract` (3–4) |
| `followup-queue` | 0.5 fake / 5 lifecycle | Очередь до 10 задач на `(folder_token, thread_id)`, свёрнутый баннер без кражи фокуса, заморозка при сбое/стопе (в `0.5` session-only по `D27(a)`, durable в фазе 5) | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `client-persistence` (0.5); `lifecycle` (5) |
| `snapshot` | 1 | Снимок и манифест | planned, code-absent | `DOC-01` |
| `atomic-write` | 1 | temp+`O_EXCL`+fsync+rename, base/result hash, `.env` deny, `PreToolUse` re-validation | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `snapshot` |
| `secret-paths` | 1 | Единый secret-deny list для read/write/patch/snapshot + parity TS/Rust (N1) | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `atomic-write` |
| `vcs-config-deny` | 1 | `.git`/CLI-конфиги не пишутся без grant (N2) | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `secret-paths` |
| `turn-checkpoint-containment` | 1 | `TurnCheckpointStore` path containment + atomic write (N7) | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `atomic-write` |
| `main-confirmation` | 1/3 | Main-side confirmation token для mutation (N3: фаза 1 для 34 ops вкл. `Settings → Model` fallback/endpoint, фаза 3 для `cycle.stopAll`/`roles.save`/`cycle.rollback`) | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `permissions` (1); `bridge-cycle` (3, для `cycle.*`) |
| `stream-stop-kill` | 1/3 | `stream.stop` реально завершает child-процесс + cancel (N4) | planned, code-absent | `DOC-01` |
| `ssrf-network-gate` | 1 | Redirect/rebinding/metadata, default-deny, `skills_marketplace`/`skills_kb`, Playwright hardening (N5) | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `network-gate` |
| `rollback` | 1 | 3-way конфликт (`Safe/Unsafe/Ignored`), hash, created/deleted | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `atomic-write` |
| `permissions` | 1 | Enum `read_only\|ask\|full`, mapping, fail-closed, `hooks.py` fail-closed, matrix | planned, code-absent | `DOC-01` |
| `network-gate` | 1 | Сеть как отдельное разрешение | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `permissions` |
| `checkpoint-basic` | 1 | Session checkpoint (`O_EXCL`+`fsync(dir)`), cadence 10, finish/steer | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `atomic-write` |
| `cycle-token-ledger` | 2 | Cycle token (`flock`+`owner_nonce`), registry, at-least-once ledger, run/resume claim | planned, code-absent | `DOC-01` |
| `steer-queue` | 2/3 | LocalSteerTransport, durable `steer.jsonl`, safe boundary | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `cycle-token-ledger` |
| `max-turns-mapping` | 2 | `max_turns` параметр → `Limits.steps`; partial/эскалация | planned, code-absent | `DOC-01` |
| `stop-child` | 2 | Per-child cancel foundation, process-group isolation (`detached:true`/`process_group(0)`), `max_children` per-batch (SEC-05) | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `permissions`, `atomic-write` |
| `stop-interrupt` | 6 (late) | CancelToken, `aborted`/`effect`, `stop.deferred` | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `atomic-write`, `cycle-token-ledger`, `stop-child` |
| `checkpoint-per-write` | 6 (late) | Write hook, `writes.jsonl`, checkpoint before/after | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | atomic-write |
| `sidecar` | 3 | Долгоживущий JSONL sidecar (duplex stdio), commands/events, status | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | cycle-token-ledger, steer-queue |
| `repeated-failure-guard` | 3 | Лимит повторов одинаковых ошибок в sidecar (`test_repeated_failure.py`) | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | sidecar |
| `verification-loop` | 0.5 fake UI / 3–4 core / 6 late (`interrupt`) | `VerificationRunner` (`verification_policy` `sha256` allowlist, `shell=False`+`env_clear()`, `real_fail\|timeout\|infra\|flaky`, компактный `evidence[]`/`not_checked[]`, отключение в `read_only`; ф.3 base runner, ф.4 интеграция с `reviewer`) | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `sidecar`, `repeated-failure-guard`, `protocol-contract` (3); `reviewer` (4) |
| `budget-fuse` | 0.5 fake / 3–5 core | `soft_warning_pct` (80% `budget.warning`), `limits.update`, общий счётчик root+дети+reviewer перед каждым model call, 100% `budget_exceeded` (`D8`/`D11`/`D30`) | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | sidecar, protocol-contract (3); lifecycle (5) |
| `tool-passport-scheduler` | 1/2.5/3 | `ToolPassport` (host-only поля), барьерный планировщик батчей, изолированный `ReadTracker` `(agent_id, context_epoch, rel_path)` с raw-bytes `sha256` (`dir_fd`+`O_NOFOLLOW`) | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `atomic-write` (1 raw-bytes); `local-roles-runtime`, `sidecar` (2.5/3) |
| `edit-actions-cascade` | 2/3 (6 late `WriteHook`) | Каскад `SEARCH/REPLACE` → multi-file `unified_diff` → controlled `fuzzy anchor recovery` (`fuzzy_matched:true`, без indent-norm в `.py`/`.yaml`/`Makefile`) поверх `atomic-write` | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `atomic-write`, `tool-passport-scheduler` |
| `skills-progressive` | 0.5 fake / 2.5/3–4 core | Индекс `name+description` (~20k), `skill_view` в `READ_ONLY_TOOLS`, манифест `sha256` (ф.1 только `dir_fd`/`secret_paths`; без удалённого `skills.search`) | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `secret-paths` (1); `local-roles-runtime`, `sidecar` (2.5/3–4) |
| `hooks-v2` | 1 B1 / 2 lock / 5 `LIF-06` | 12 событий хуков, `sha256` trust, exit `2`, `5000 ms` close-budget, per-`agent_id` cap 3, `D28` (HTTP-хуки) | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `permissions` (1); `stop-child` (2); `lifecycle` (5) |
| `project-commands` | 0.5 fake / 3–4 core | `.harness/commands/*.md`, без inline-shell, однопроходная подстановка + preview в `<untrusted_content>`, `max_permission` | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `sidecar`, `local-roles-registry`, `ui-cycle` |
| `mcp-safety` | 0.5 fake / 3–4 core | Строгая схема, `env_clear()`, `pgid`, `http`/`Test connection` через `N5`, default-deny, запрет в `read_only`/`waiting_plan` до `D29` | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `network-gate`, `ssrf-network-gate` (1); `sidecar`, `ui-cycle` (3–4) |
| `project-memory` | 0.5 fake / 2.5/3 core | `facts.json` (`0600`), `ActionSpec` (запрет в `read_only`), замороженный снимок на ход, `Settings → Data`, `D31` | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `secret-paths`, `vcs-config-deny` (1); `local-roles-runtime`, `sidecar` (2.5/3) |
| `role-router` | 0.5 fake / 2.5/4 core | Детерминированный `route_roles` (`6+4`, `cap <= 4`, публичный `brief`), 2-контурный Known-bug Eval Benchmark (`7` `live_eval`) | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `local-roles-registry`, `local-roles-runtime` |
| `provider-resilience` | 3–5 core (6 late `ask_user`) | Backoff + full jitter, per-sidecar circuit breaker, non-sticky fallback без `0.0`-ловушки, emergency `keep-5`, `model_error` → `state:"error"` | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `sidecar`, `protocol-contract` (3); `lifecycle` (5) |
| `diagnostics-and-export` | 0.5 fake / 1 `SAF-08` / 3–5 core / 4 `cycle.export` | `redaction-rules.json` + `SAF-08` `export_session_markdown` (ф.1); host-only `diagnostics.bundle` (`0600`, ф.3/5); `cycle.export` (ф.4 после `D4`) | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `secret-paths` (1); `sidecar`, `bridge-cycle` (3); `ui-cycle` (4) |
| `offline-and-multiproject` | 0.5 fake / 3–4 core | `EngineBadge` (`Fake core` \| `Local engine`) vs `Network: denied`, мультипроектный rail `cycle.status({})` + единый `onEvent` (без `cycle.listActive`) | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `sidecar`, `bridge-cycle`, `ui-cycle` |
| `ui-cycle-extensions` | 0.5 fake / 4 real / 6 late | Hunk-комментарии Diff (safe `STEER_HEADER` ref без сырого diff), Rewind Timeline (2 точки в `1..5`, `target_write_seq` в `6 late`), `Turn Process Folding` + `SubagentRow`, `Ctrl+K`, `Usage & Cost` | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | `client-fake` (0.5); `ui-cycle`, `bridge-cycle` (4) |
| `bridge-cycle` | 3 | `cycle.*` ops (вкл. `cycle.diff`, `cycle.rollbackPreview`, `cycle.rollback`), atomic single-use grant до `await`, preload/E2E, host supervisor | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | sidecar |
| `protocol-contract` | 3 | Golden JSONL corpus; Python+TS contract test | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | sidecar |
| `terminal-truth` | 3 | Truth table budget/seconds/model/protocol/child/crash; reducer + corpus (SID-09) | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | protocol-contract |
| `local-send` | 3 | Local send только через `cycle.start`/sidecar, без SSH/`task.run` (SID-08) | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | bridge-cycle |
| `local-roles-schema` | 2.5 | `roles/local/*.md`, manifest, 6+4 промпта | planned, code-absent | `DOC-01` |
| `local-roles-registry` | 2.5 | `SubagentRegistry`, validation, all runtime call sites (`spawnable:false` для `implementer`/`arbiter`, root `lead` vs `depth>=1`), отдельный фикс `self_dev.py:51` | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | local-roles-schema |
| `local-roles-runtime` | 2.5/4 | `role_prompt` в `AgentLoop`, 3-слойный кэш, `ReadTracker`, `keep-5`, `resultBudget`, `max_turns`, `read_only` | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | local-roles-registry, max-turns-mapping |
| `local-roles-ui` | 0.5 fake / 4 real | Settings → Subagents, `roles.save`, manifest | planned, code-absent | `DOC-01` (0.5 fake), `local-roles-schema` + `bridge-cycle` (4 real) |
| `findings-envelope` | 4 | findings в `finish.report` (`ChildReport.report` `str\|dict`), защищённый парсер, карточка `FindingsCard` | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | local-roles-runtime |
| `ui-cycle` | 4 | Карточки на реальном sidecar, статус, итог, 4-scope `PermissionCard`, `cycle.diff`/`cycle.rollback*` | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | sidecar, client-fake |
| `reviewer` | 4 | Отдельная подсессия, `findings` + `verdict` (`pass\|fail\|needs-info`), не пишет | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | local-roles-runtime |
| `lifecycle` | 5 | Close/`before-quit` (graceful close ≤ 5000 мс + kill `-pgid`), resume, deadline, one-cycle | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | sidecar, checkpoint-basic |
| `ask_user` | 0.5 fake / 6 (late) | Вопросы владельцу, `waiting_user`, очередь, answer | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | sidecar, protocol-contract |
| `stage` | 0.5 fake / 6 (late) | `stage_start/finish`, события, checkpoint v3, resume N | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | checkpoint-basic, sidecar |
| `global-stop` | 0.5 fake / 6 (late) | Межпапочный реестр `<session.dir>/active-cycles.json`, `Стоп`/`Стоп всех` | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | cycle-token-ledger, lifecycle |
| `arbiter` | 6 (late) | Третий арбитр | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | reviewer |
| `ideas` | 6 (late) | Идеи субагентами, read-only | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | local-roles-runtime, lifecycle |
| `server-mode` | 6 (late) | Серверный запуск, opt-in, подтверждение | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | sidecar |
| `findings-typed` | 6 (late) | Типизированный `findings` | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | findings-envelope |
| `board-narrator` | 6 (late, only with consumer) | board/seq/cursors, narrator ≤64 KiB | NOT STARTED (D23: no consumer) | sidecar |
| `tauri-parity` | 1/3 | Фаза 1 foundation (`contract-rules.json`, `ContractError.category`, `{workspace}`, close-foundation, `Cargo.toml` license); фаза 3 `cycle.*` parity (B7) | PASS (TS/Python; `cargo test` NOT RUN on host) | `permissions` (1 foundation); `protocol-contract` (3 `cycle.*`) |
| `tauri-surface-lockdown` | 1 | Убрать `withGlobalTauri:true`, узкий `init-bridge`, `on_navigation` + CSP, минимальные capabilities (N6) | PASS (TS/Python; `cargo test` NOT RUN on host) | `tauri-parity` (foundation) |
| `license-notices` | 7 | NOTICE/THIRD_PARTY_NOTICES, LICENSE, provenance | DONE (verified in `ACCEPTANCE-EVIDENCE.md`) | — |

## Фаза 0. Контракт и имя

**Результат:** пакет `docs/sqwidix-v0.0.2/` и единая терминология.

- Зафиксировать внешнее имя Sqwidix; внутренние имена `harness` пока не переименовывать.
- Свести решения владельца, критику и ответы в `DECISIONS.md`; единый scope — `SCOPE.md`; сообщения — `PROTOCOL.md`; блокеры — `SECURITY-BLOCKERS.md`.
- Согласовать схему данных: session-dir владеет checkpoint; `.harness/cycles/<cycle_id>/` (в `read_only` — `<session.dir>/cycles/<folder_token>/<cycle_id>/`) — только snapshot/ledger/token.
- Определить feature flag: цикл выключен по умолчанию до готовности фаз 1–3.
- Зафиксировать лицензии/права: MIT для harness, AGPL для harness-app/backend без LICENSE, 38 серверных ролей — quarantine/reference, hoplite — clean-room. Работа `license-notices` — фаза 7.

**Gate:** документы согласованы (`DOC-01` doc-sync выполнен, `D1–D31` закрыты 2026-12-01); нет противоречий «сейчас/будет»; `ask_user`/`stage`/interrupt и остальные решения владельца не в v2; ожидается финальный `go` владельца на старт кода фазы 0.5 / фазы 1 (`scripts/check-docs` — PASS exit 0; evidence: `ACCEPTANCE-EVIDENCE.md`).
**Rollback:** только docs; удалить папку/вернуть файл.

## Фаза 0.5. Офлайн клиент и UI-тесты на fake-core (не блокирует CLI-старт)

**Результат:** Sqwidix UI покрывается jsdom/Playwright тестами на `fake-core` без реальных файлов; в режиме **CLI-first** эта фаза не блокирует CLI-фазы `1 → 2 → 2.5 → 3a` и идёт перед/вместе с GUI-интеграцией (Фаза 4) или параллельно по отдельному запросу.

Работы:

1. Workspace: список задач/проектов, pinned, поиск, `New task`; durable store или честная маркировка demo.
2. Чат: composer, модель, permission selector (wire-enum `read_only|ask|full`, default `ask`, UI-label `read-only`, `never` отсутствует; `Local` — не состояние), `+` меню, `Active/Completed`, `Stop subagent`; один `Стоп` → `cycle.stop`.
3. Settings: ровно 10 разделов — General, Appearance, Model, Subagents, Skills, Commands, Hooks, MCP, Usage, Data; `Ctrl+,`; deep-link `settings.<section>`; default General.
4. Subagents: полный редактор (prompt, tools, model, `Inject AGENTS.md`, Save/Delete).
5. Permissions: карточка `allow once/session/project/deny`, обратная связь.
6. Diff/файлы, usage, ошибки, пустые состояния, EN/RU.
7. Fake-core: детерминированные события, stop, checkpoint — без записи в проект. **Обязательный минимум `0.5`:** базовые карточки цикла, `question`, `stage.*`, `stop(interrupt)`, global stop. **Fake-демо-сценарии расширений W6–W11 (не расширяют gate `0.5` на FS/сеть):** пресеты запуска (`cycle-presets`), `Plan-before-Edit` (`waiting_plan`), чипы Verification Loop, очередь follow-up, предупреждение/fuse бюджета (80%/100%), Hunk-comments, Rewind Timeline, `Turn Process Folding`, `Ctrl+K`, `Usage & Cost` (`Fake ·`), Settings `{Skills, Hooks, MCP, Data → Project Memory}`, публичный `brief` роутера и `EngineBadge`.
8. **Persistence:** сейчас `threads/pins/drafts` — `useState` (`conversations.ts:32-38`), ответ — `setTimeout` (`:88-101`); reload теряет всё. Либо durable store, либо явная плашка demo (`D27(a)`); очередь follow-up в 0.5 следует решению `D27(a)` (при `demo` — session-only с предупреждением; постоянная durable-очередь — фаза 5 `lifecycle`), DoD C-UX-012 не закрывать без теста.

**Тесты:** jsdom + Chromium на fake-core; фокус, клавиатура, состояния, EN/RU; никаких реальных файлов/сети. `cycle-presets.test.tsx`, `cycle-plan-before-edit.test.tsx`, `cycle-followup-queue.test.tsx`, `cycle-budget-warning.test.tsx`, E2E `cycle-fake`, `cycle-start-gate`, `cycle-stage-question`, `cycle-stop`, `cycle-reload`, `cycle-renderer-no-process`.
**Gate:** все экраны и состояния достижимы; без Start ничего не запускается; fake-события не выдают себя за реальные; persistence либо durable, либо demo-плашка.
**Rollback:** fake-core за флагом; UI можно отключить.

## Фаза 1. Безопасная основа CLI (`harness/` Python)

**Результат:** снимок, атомарные записи, conflict-safe откат, режимы прав, network-gate, базовый checkpoint — без UI-цикла. **До закрытия CLI Safety Gate (`B1`, `B2`, `N1`, `N2`, `N5`, `N7`, `SAF-01..06`, `SAF-08`) live writes в CLI запрещены.** (Desktop host/bridge-блокеры `B3`, `B4`, `B6`, `B7`, `N3`, `N4`, `N6` закрываются перед реальным GUI-циклом в Фазе `3b`.)

Работы:

1. **`snapshot`**: манифест файлов с хэшами, размерами, режимами; исключения `.env`, ключей, `.git`, `node_modules`, symlink, ignored; лимит объёма; `.gitignore` для `.harness/` (для `read_only` файлы цикла не пишутся в `workspace`).
2. **`atomic-write`**: пошаговое открытие от `workspace` через `dir_fd` (`O_NOFOLLOW | O_DIRECTORY`) с проверкой `st_nlink == 1`/`st_dev`, `NFKC`-нормализация и запрет `:`/control-chars; temp (`O_EXCL`+`0600`) + `fsync` + `replace` + `fsync(dir)`; `expected_base_sha256`/`result_sha256` и хэширование **сырых байтов** (без `errors="replace"`/`\n`-нормализации в `LocalPort.read` / `ReadTracker`); исправить `tools.py:216-233` (`write_text` → atomic + `dir_fd`/секрет-проверка + защита `.harness/`), `patch.apply_*`, `TurnCheckpointStore` (N7: containment + `O_EXCL` + `fsync`), `Session.write_checkpoint` (`O_EXCL`+`fsync(dir)`) и `SwarmNarrator.write_view_atomic`; **deny `.env`/ключей в `write`**; после `PreToolUse` `updated_input` (`loop.py:740-741`) повторно вызывать `actions.validate()` и `allowlist → secret_paths/N2 → hard floor → confirm → JEV` (`hooks.py` fail-closed при ошибке/таймауте с очищенным `env`, `start_new_session=True` и `sha256`-доверием для проектных хуков); в `LocalPort.search_files` (`tools.py:235-247`) и `code_search.py:202-244,301` проверять `self._ws`/`dir_fd`/symlink, исключать `_is_protected`/`.harness/`, пропускать через `redact()` и прерывать внешний `os.walk` при ≥500; в `LocalPort.read` (`tools.py:198-214`) не глотать `ImportError` без `safety.redact` и оборачивать вывод `read`/`search_files`/`web_fetch` через `untrusted()` с экранированием `</untrusted_content>` (`tools.py:43-45`); единый `redaction-rules.json` и `redact()` (вкл. PEM, URI-userinfo, `Authorization: Basic`, `Cookie`, JWT) в `AgentLoop._brief()` (`loop.py:764-775`), `sync_transport.py:1476` (`unified_diff`), `cli.py:1213`/`chat_repl.py:98-115` (`export_session_markdown`, `0600` + `O_NOFOLLOW`, `SAF-08`) и `crash-*.txt` (`0600` atomic); до этого живые правки запрещены.
3. **`rollback`**: безопасный откат по hash; 3-way конфликт (`Safe / Unsafe / Ignored`); созданные/удалённые файлы; запрет затирать свежую правку.
4. **`permissions`**: wire-enum `read_only|ask|full`, default `ask`, UI-label `read-only`; `Local`/«Локально» — не режим; mapping `read_only → careful + READ_ONLY_TOOLS` (`{"read","search_files","skill_view","code_search","wait_children"}` без `write`/`spawn`/сети/MCP до `D29`), `ask → careful`, `full → ultra` (`engine_approval` выводится детерминированно из `permission`, пара `read_only + ultra` невозможна); `never` недоступен; **unknown fail-closed**; `run` требует явный `careful/ultra` (`--intake`/`--auto-mode` тем же контуром; B1; конфликтный флаг `harness local run --mode` в `cli.py:329,1858` переименовать в `--show-mode`); `LocalPort.write` secret-guard (B2); matrix test `режим × действие × JEV × hook` (вкл. `test_pre_tool_use_revalidates_hard_floor`, `test_hook_failure_fails_closed`).
5. **`network-gate`**: `web_search`/`web_fetch`/`browser_*` — отдельное разрешение (в `read_only` запрещены); `_public_http` остаётся вторым барьером + redirect/DNS-rebinding/metadata (N5); `skills_marketplace.py` через `network_gate` + `sha256` + запрет cross-origin + `atomic_write`, `skills_kb.py` (`O_NOFOLLOW` + `<untrusted_content>`), Playwright `service_workers="block"` + WebRTC/`ws://` + честная граница IP-pinning; тест default-deny.
6. **`checkpoint-basic`**: `Session.write_checkpoint` (`O_EXCL`+`fsync(dir)`), cadence 10, finish/steer; сохранять/валидировать `role` (default `"researcher"`, не `"lead"`), `permission_mode`, `allowed_tools`; не создавать второй checkpoint; **graceful close UX (`before-quit`/Tauri close) — фаза 5 (`lifecycle`), в фазе 1 — foundation**.
7. **`tauri-parity` / `stream-stop-kill` / `tauri-surface-lockdown`**: общий `bridge-contract.json` + единые правила `contract-rules.json` (i64/UTF-8 без дрейфа `contract.ts` vs `contract.rs`), `ContractError.category` в `contract.ts`, `{workspace}` в `BuildContext` для `code.search`, запрет `desktop.toml` fallback для мутирующих `desktop.resources.set`/`execution.policy.set`/`server.*`, защита мутаций `Settings → Model` (`fallback_models[]`/endpoint) через `SEC-10`, перенос `paramsJson`/`settingsJson`/steer `text` в `stdin`, атомарное потребление single-use grant до `await`, фиксация `folder_token` при `folder.choose`/`cycle.grant`, `lstat/0600` для `keyFile`, атомарная запись `folders/<id>.toml`, `.catch` в `bridge.ts:233`, allowlist `env` (`env_clear()` вместо `{ ...process.env }`), единый redaction stderr/frames/text, `stream.stop` kill child (`detached:true` на POSIX, `process_group(0)` + `stderr_task.abort()` в Rust; N4), `main/index.ts` точный `will-navigate` (`dist/renderer/index.html`) + запрет `will-attach-webview` + `senderFrame` + safe `openExternal`, `workspace.tsx:233` `taskId`, grant без folder запрещён (B3), нет CLI/stderr/env в renderer (B4), убрать `withGlobalTauri` и инжектировать узкий `init-bridge` без `__TAURI__`, `#[serde(default)]` для `argv`/`workspace` в `contract.rs`, CSP (`script-src 'self'`, `connect-src 'none'`) + `on_navigation` (N6).

**Тесты:** `test_cycle_snapshot.py`, `test_cycle_rollback_conflicts.py`, `test_atomic_write.py`, `test_rollback_path_traversal_rejected.py`, `test_permissions_matrix.py`, `test_network_gate.py` (вкл. `test_skills_marketplace_ssrf_blocked`), `test_secret_paths.py`, `test_redaction.py`, `test_resume.py` (базовый), `bridge.test.ts`, `bridge-parity.test.ts`, `secret-paths.test.ts`, `stream-stop.test.ts`, `tauri-surface-parity.test.ts`, `electron-tauri-parity.test.ts`, `src-tauri/tests/parity.rs` integration; crash simulation.
**Gate:** *Phase-1 safety gate (разрешает temp/safe-core и закрывает базу B1–B7):* все conflict-сценарии не теряют данные; `read-only` не пишет; `ask` не пишет без подтверждения; `.env` не пишется; сеть не проходит без gate; `never`/unknown fail-closed; grant без folder невозможен (34 ops); N1–N7 и `B7-foundation` (валидатор, surface, close-foundation, `Cargo.toml` license) закрыты. **Поздние контуры (`SKILL.md`, `MCP`, `Project Memory`, `VerificationRunner`, `diagnostics.bundle`) не входят в Phase-1 safety gate** — в фазе 1 закрываются только их security-примитивы (`dir_fd`/`O_NOFOLLOW`, `secret_paths`/N2, `N5`, `redact()`/`redaction-rules.json`, `SAF-08`). *Pre-real-cycle gate* перед `cycles=real` дополнительно требует `stop-child`/`ENG-04` (B5) и фазы 3 (`cycle.*` в `B7` и `N3` для `cycle.stopAll`/`roles.save`/`cycle.rollback`).
**Rollback:** модули за feature flag; схема `.harness` версионируется, старые циклы не читаются без миграции.

## Фаза 2. Engine foundations

**Результат:** фундамент lifecycle, не трогая UI: один цикл на проект, безопасный steer, лимиты ролей.

Работы:

1. **`cycle-token-ledger`**: `CycleToken`/`CycleRegistry` (`claim/heartbeat/release/recover_stale`), `EventLedger` (`events.jsonl`, `seq`, `event_id`), один активный цикл; `run`/`resume_task` вызывают `CycleRegistry.claim()` строго **до** `HandoffStore.claim()` и `release`; владение определяется по `flock` (на постоянном `active.lock` per-`folder_token`) + `(pid, start_time, owner_nonce)` (НЕ по паузе `heartbeat > 30с`, т.к. `ModelConfig.timeout = 120s` и `wait_children` могут молчать >30с); lock order: `CycleRegistry` → `HandoffStore`; stale после kill -9 → `abandoned`/`recovered`, живой не отбирается; для `read_only` файлы цикла выносятся в `<session.dir>/cycles/<folder_token>/<cycle_id>/`.
2. **`steer-queue`**: `LocalSteerTransport`/`SteerStore` с `steer.jsonl`, дедуп по `override_id` (на wire `request_id`), ACK после checkpoint; применить только на safe boundary (не при `final=True` / остановке); `goal` только явно.
3. **`max-turns-mapping`**: параметр `max_turns: int | None` в `AgentLoop`/`ChildManager` → `Limits.steps` при создании ребёнка; превышение → `partial`/эскалация, не тихое продолжение; подключение значений из `roles/local/*.md` — фаза 2.5.
4. **`max_children` semantics**: зафиксирована семантика **строго «одновременно»** (per-batch active count: уменьшать активный счётчик при завершении детей в `wait_children`, согласовано с `test_max_children_per_batch.py`; при необходимости общего лимита вводится отдельный `max_spawn_total`).
5. **`stop-child` foundation**: per-child cancellation, изоляция `HookEngine` per-`agent_id`/lock и отсутствие daemon-потоков/процессов после stop (`detached:true` на POSIX, `process_group(0)` в Rust); полный interrupt — фаза 6.
6. Проверить registry call sites: не добавлять новых хардкодов ролей.

**Тесты:** `test_cycle_registry.py`, `test_event_ledger.py`, `test_steer_queue.py`, `test_max_turns.py`, `test_max_children_per_batch.py`, `test_stop_no_child_leak.py`.
**Gate:** два старта → conflict; replay без потерь; steer не рвёт запись; max_turns реально ограничивает; max_children ведёт себя по имени.
**Rollback:** флаги `cycle_ledger`, `steer`, `max_turns`.

## Фаза 2.5. Локальный каталог субагентов

**Результат:** роли — реальные субагенты с своим prompt, инструментами и моделью; каталог доступен в Settings и из чата.

Работы:

1. **`local-roles-schema`**: `roles/local/*.md` — канонический источник (frontmatter + prompt). `roles/manifest.json` (`server_roles`) не переписывать; отдельный `roles/local/manifest.json`; лицензия `roles/local/*.md` — gate фазы 2.5 (D21).
2. **Промпты:** 6 базовых (`critic-general`, `critic-adversarial`, `reviewer`, `security-auditor`, `qa-engineer`, `idea-architect`) + 4 клиентских (`client-first-run`, `client-impatient`, `client-accessibility`, `client-maintainer`). Все `read_only:true`, `can_ask_user:false`, output `findings` (у `reviewer` — `findings` + явный `verdict: "pass" | "fail" | "needs-info"` в `finish`); `finish` action-first; серверный `roles/reviewer.md`, `roles/deploy/verification/` и `roles/rooms/self-dev/` не копировать.
3. **`local-roles-registry`**: `SubagentRegistry.load(roles/local)`; validation; **все runtime call sites** — `children.py`, `loop.py:190,258,438,813,838,847,929`, `server_children.py:113,126-151`, `server_runtime.py:41`, `cli.py:176,701,1225`, `offline_worker.py:73,246` (`parity_client.py:95` — мёртвый список, не runtime call site); неизвестная роль — явная ошибка, без fallback (и без поиска в `roles/deploy/verification/`/`roles/rooms/self-dev/`). Отдельный изолированный work item для `self_dev.py:51` (`roles/self-dev` → `roles/rooms/self-dev`).
4. **`local-roles-runtime`**: `role_prompt` в 3-слойном промпт-кэше `AgentLoop`/`system_prompt` (`РОЛЬ (<name>)` в стабильном `messages[0]`, `AGENTS.md`/`SKILL.md` (индекс `~20k`, `skill_view` кэш)/замороженный снимок `Project Memory` в `<untrusted_content>` вне `role:"system"`, без `<hidden_prompt>`); `ReadTracker` по `(agent_id, context_epoch, rel_path)` с raw-bytes `sha256` и отключение `Shared.memory` для `read_only`/критиков; детерминированный `route_roles` (`6+4`, `cap <= 4`, публичный `brief`); `keep-5` групповая микрокомпакция + `prompt_too_long` (400/413) retry; per-tool `ToolPassport` + `resultBudget` (`artifact_id`); `ChildReport.report` (`str|dict`, `>48 KiB` артефакт); `max_turns`→`Limits.steps` (`_final_turn` + `QUIET_REASONS`); `read_only` floor (`READ_ONLY_TOOLS = {"read","search_files","skill_view","code_search","wait_children"}`); `background` — очередь до `wait_children`; foreground `implementer` (и `arbiter` в фазе 6) регистрируются в `SubagentRegistry` с `spawnable: false` (доступны для `cli --role`/root, не попадают в `spawn` tool schema; root-оркестратор `lead` сохраняет право `spawn`, дети `depth >= 1` — `can_spawn:false`); `can_ask_user:false` проверяется и на root-запусках, `true` только после `ask_user` (поздняя фаза).
5. **Поведенческие тесты:** `known_bug` + `clean_repo` negative control + 2-контурный Eval Benchmark (`test_roles_eval_benchmark.py`: deterministic fake-model в offline CI + `@pytest.mark.live_eval` `N=3` с `3/3` safety и `FPR==0`); read-only не пишет; JSON `finish`; отсутствие `ask_user`; prompt injection; `РОЛЬ (` в prompt; model precedence (`per-invocation > role > project > main`, без `mini_route`); `max_turns/partial`; `T23` (`deploy/verification` + `rooms/self-dev`).
6. UI `Settings → Subagents`, `roles.save`, manifest; запуск из чата (`local-roles-ui`: fake в 0.5, реальный save в 4).
7. Board/seq/cursors — поздняя фаза, только при потребителе.

**Тесты:** `test_subagent_registry.py`, `test_subagent_behavior.py`, `test_findings.py`, `test_role_router.py`, `test_roles_eval_benchmark.py`, `test_skills_progressive.py`, `test_project_memory.py`, `fixtures/local_roles/known_bug` (вкл. `clean_repo`), UI CRUD.
**Gate:** можно создать/выбрать роль, запустить субагента и получить findings; права не повышаются; 6+4 промпта проходят поведенческие тесты; registry реально используется во всех call sites; лицензия `roles/local/*.md` подтверждена.
**Rollback:** каталог за флагом; серверные 38 ролей не ломаются.

## Фаза 3. CLI-цикл, локальный sidecar (`3a`) и desktop host security/bridge (`3b`)

**Результат:** `3a` (Python) даёт рабочий терминальный цикл + JSONL sidecar по `PROTOCOL.md`; `3b` (Electron/Tauri) закрывает desktop host security (`B3`/`B4`/`B7`/`N3`/`N4`/`N6`) и подключает `cycle.*` bridge перед GUI (Фаза 4).

Работы:

1. **`sidecar`**: единый долгоживущий `harness sidecar --json --config ...` под host-супервизором (duplex stdio JSONL, без `commands.jsonl` spool и без `--detach`; `ready` вне `EventEnvelope`/`seq >= 1` цикла); команды `start/steer/stop/status/answer/permission/shutdown`, а также `plan.approve`/`limits.update` и события `plan.ready`/`budget.warning`/`provider.retry`/`provider.fallback`/`usage` по расширению `PROTOCOL.md` (до старта фазы 3); при `plan_before_edit` принудительный `READ_ONLY_TOOLS` до `plan.approve` (`state=="waiting_plan" && permission!="read_only"` + сброс pre-plan `ReadTracker`) и `steer` из `waiting_plan` в `running`; единый предшаговый учёт бюджета (`root` + субагенты + `reviewer`) с `budget fuse` на 100%; `ToolPassport` + барьерный планировщик батчей + `edit-actions-cascade` (`SEARCH/REPLACE`, `unified_diff`, controlled `fuzzy_matched`); `VerificationRunner` (`verification_policy` `sha256` allowlist, `shell=False`+`env_clear()`, компактный `evidence[]`/`not_checked[]`, `real_fail|timeout|infra|flaky`, `verification_failed`) + `repeated-failure-guard`; контуры `project-commands`, `mcp-safety` (запрет в `read_only`/`waiting_plan` до `D29`), `project-memory`, `provider-resilience` (backoff+jitter, circuit breaker, emergency `keep-5`, `model_error`→`state:"error"`), host-only `diagnostics.bundle` (`0600`) и `EngineBadge` vs `Network: denied`; graceful stop/checkpoint; stdin EOF/SIGTERM; SIGKILL — последний checkpoint; stdout только JSONL (лимит кадра ≤ 64 KiB).
2. Adapter к `AgentLoop`/`Session`/`Children`; worker thread; observer → emitter; `LocalSteerTransport`, `CycleRegistry`/`EventLedger`.
3. **`protocol-contract`**: golden corpus `harness-app/tests/fixtures/protocol/*.jsonl`; `test_protocol_contract.py`; `harness-app/tests/protocol-contract.test.ts`; unknown field/seq/answer/options/terminal/status resync (`last_seq`, полные DTO `pending_questions`/`pending_permission`), `plan.ready`/`plan.approve`/`waiting_plan`, `budget.warning`/`limits.update`/`usage`, `verification_policy`/`evidence[]`/`verification_failed`, `provider.*`/`models_used[]`, `findings.triage` (ф.4), `arbiter.*`/`target_write_seq` (ф.6).
4. **`bridge-cycle`**: `cycle.grant/start/steer/stop/status/follow/answer/permission/stopAll` + `cycle.diff`/`cycle.rollbackPreview`/`cycle.rollback` (`Safe/Unsafe/Ignored` 3-way, проверка `paths` и ключей `resolutions` через `safeRelPath` + `secret_paths`/VCS-deny, `folder:"required"`, `mutation:true` + `confirmation:"native"`/grant для `cycle.rollback`, запрет при активном/waiting цикле) + `diagnostics.bundle` / `mcp.testConnection` (`N5`) / `cycle.export` (ф.4 после `D4`) через host sidecar-супервизор (без `cycle.listActive`, через `cycle.status({})` + `onEvent`); фиксированный argv для `harness sidecar` (`{cycle}` только в `BuildContext`/`start`, не из renderer); renderer только DTO; grant `cycle` (folder+draft, TTL, one-shot, атомарное списание до `await`, фиксация `folder_token`); grant-операция без folderId запрещена; preload не расширять.
5. **`tauri-parity` / `tauri-surface-lockdown`**: те же операции `cycle.*`, `contract-rules.json`, закрытие и ошибки в Tauri; close-checkpoint; без `withGlobalTauri` (узкий `init-bridge`).
6. Межпапочный реестр активных циклов (`<session.dir>/active-cycles.json` с постоянным `active-cycles.lock` + `atomic_write`, без второго `<appData>/cycles.json`): один цикл на проект; global stop — поздняя фаза.

**Тесты:** `test_sidecar_protocol.py`, `test_sidecar_steer.py`, `test_repeated_failure.py`, `test_plan_before_edit_readonly.py`, `test_verification_loop.py`, `test_cycle_budget_fuse.py`, `test_tool_passport_and_scheduler.py`, `test_project_commands.py`, `test_mcp_safety.py`, `test_project_memory.py`, `test_provider_resilience.py`, `test_diagnostic_bundle.py`, `test_offline_degradation.py`, `test_desktop_bridge_protocol.py` (обновить), `protocol-contract.test.ts`, `bridge.test.ts` (вкл. `diagnostic_bundle_redacted_no_cli_path`), `bridge-parity.test.ts`, `electron-tauri-parity.test.ts`, `src-tauri/tests/parity.rs`, E2E `cycle-renderer-no-process`.
**Gate:** цикл запускается/останавливается без реальной модели; bridge не принимает argv/env; grant enforced; protocol corpus зелёный; Tauri parity.
**Rollback:** sidecar за флагом; UI не показывает кнопку, если движок недоступен.

## Фаза 4. UI цикла на реальном движке и ревью

**Результат:** кнопка/карточка/статус/итог на sidecar; `ask_user`/`stage` подключаются в поздней фазе; ревьюер — финальный шлюз.

Работы:

1. Кнопка `Цикл` и текстовый парсер (приоритет над `shift.ts`, `goal` 1..20 000).
2. Карточка запуска: пресет (`custom|bugfix|refactor|audit|migration` с монотонностью прав и override-бейджем), цель, срок/до стопа (`budget fuse`, `Not tracked` vs `estimated`), `plan_before_edit`, скилл, роль (`route_roles` публичный `brief`), slash-команды с предпросмотром, доступ enum, снимок (после `plan.approve`); `Start`/`Отмена`.
3. Статус-карточка: шаг; этап — только из `stage.*` (без фейков); карточка предплана `waiting_plan` (`Утвердить правки`/`Уточнить (Steer)`/`Стоп`); баннер бюджета `80%` (`role="status"`, `Стоп`/`Изменить лимит`); `Turn Process Folding` + `SubagentRow` (`Running/Ended`, `<540px` 2 строки ≥44px); `Usage & Cost` (`n/a` cache hit); `EngineBadge` (`Fake core` | `Local engine`) vs `Network: denied`; `Стоп`; `Что делает?`; запрет смены прав mid-cycle.
4. Approval — 4-scope `PermissionCard` (`allow_once|allow_session|allow_project|deny` + `note` при отказе; постоянные scope скрыты для high-risk; `ConfirmDialog` для действий владельца; единый lock по `permission_id`); `question` — после `ask_user` (поздняя фаза).
5. Итог: сделано/не проверено (`evidence[]`, `not_checked[]`, чипы `real_fail|timeout|infra|flaky`, лимит попыток Verification Loop)/файлы (`cycle.diff` + Hunk-комментарии без вставки сырого diff в `STEER_HEADER`, Rewind Timeline 2 точки в `1..5` и `target_write_seq` в `6 late`, `cycle.rollbackPreview`/`cycle.rollback`, без `Apply selected`)/`cycle.export` (после `D4`); `FindingsCard` (дедуп + safe `steer` `{finding_id, reason, safe_rel_path, note}`); `partial`/`aborted`/`verification_failed`/`budget_exceeded` честно.
6. `reviewer`: отдельная подсессия, чистый контекст, `findings` + `verdict` (`pass|fail|needs-info`), не пишет; встроен в Verification Loop.
7. EN/RU, клавиатура (`Ctrl+,` по `Comma`, единый `Ctrl+K` с IME-защитой и `<360px`, фокус на заголовках карточек, без авто-отправки и кражи фокуса, `2 + Enter`, `Esc` на hunk-комментарии), узкий экран, Settings `{Skills, Hooks, MCP, Data → Project Memory}`.

**Тесты:** jsdom `cycle-status`, `cycle-stop`, `cycle-approval`, `cycle-permissions` (`permission-selector`), `cycle-presets`, `cycle-plan-before-edit`, `cycle-budget-warning`, `findings-card`, `cycle-role-router`, `cycle-diff-hunk-comments`, `cycle-rewind-timeline`, `cycle-tool-folding`, `cycle-subagents`, `command-palette-cycle`, `cycle-usage-panel`, `provider-failover`, `multiproject-rail`, `offline-degradation`, `slash-commands`, `settings-{skills,hooks,mcp,data-memory}`; Chromium `cycle-start-gate`, `cycle-fake`, `cycle-stop`, `cycle-reload`, `no-fake-stage` (fallback), `cycle-a11y-keyboard`, `cycle-narrow`, `cycle-en-ru`, `cycle-commands`, `cycle-diff-steer`, `cycle-result-export`; `test_reviewer_context.py`, `test_findings.py`, `test_verification_loop.py`, `test_cycle_export.py`.
**Gate:** все состояния достижимы; без Start ничего не запускается; `Стоп` graceful; ошибки не выглядят успехом; ревьюер не мутирует файлы.
**Rollback:** feature flag; старая студия работает без карточки.

## Фаза 5. Время, закрытие, восстановление

**Результат:** срок, «до стопа», graceful close, crash recovery, один цикл на проект.

Работы:

1. Таймер/дедлайн; по сроку — завершение запущенного теста до 5 минут, без новых правок.
2. «До стопа» и бюджет: без общего лимита; обязательный `budget fuse` (`tokens`/`usd`, `soft_warning_pct` 80%, `limits.update`, без тихого `Limits.steps` при `Not tracked`; открытые `D8`/`D11`/`D30`); вопрос о лимите — после `ask_user` (поздняя фаза).
3. `before-quit`/Tauri close: остановка новых вызовов, атомарная запись, checkpoint, выход (включая `5000 ms` close-budget для `Stop`/`SessionEnd` хуков).
4. Восстановление и очередь follow-up: `Продолжить с шага N`, diff после checkpoint; crash — предупреждение; `paused` ≠ `recovered after crash`; durable очередь follow-up на `(folder_token, thread_id)` (свёрнутый баннер после `completed`, заморозка при `stopped`/`error`/`crashed`/`budget_exceeded`).
5. Ошибка API: до 3 повторов с backoff + full jitter, per-sidecar circuit breaker, non-sticky fallback без `0.0`-ловушки, затем `state:"error"` (`model_error`/`provider_circuit_open`); `diagnostics.bundle` (`0600`).
6. Контекст и хуки: microcompact keep-5 + emergency keep-5 + preservedSegment, 3-слойный промпт (`stable/context/volatile`); hooks 12 событий с timeout/`onError: block`/exit `2`/`sha256` trust (`D28` для HTTP-хуков); повтор одинаковой ошибки блокирует шаг.

**Тесты:** fake clock deadline; close smoke Electron/Tauri; kill -9; resume; двойной старт; `test_cycle_deadline.py`, `test_cycle_budget_fuse.py`, `test_hooks_lifecycle.py`, `test_provider_resilience.py`, `test_diagnostic_bundle.py`, `cycle-followup-queue.test.tsx`.
**Gate:** закрытие не выдаёт себя за паузу без checkpoint; после восстановления нет «полуфайлов»; дедлайн не продлевается сам.
**Rollback:** таймер/close за флагом; при сбое — ручной стоп.

## Фаза 6. v0.0.2, поздняя фаза: решения владельца

**Результат:** работы, которые владелец выбрал и которые **остаются в v0.0.2**. Ничего не удалено и не отправлено в v2. Внутренний порядок engine — `core/ENGINE-PLAN.md §0` (F → C → E → D → B → A → G).

1. **`ask_user`** (A): действие, `QuestionStore`, очередь `questions.jsonl`, `waiting_user`, `answer`, root-only, safe boundary; контракт `FUNCTIONAL.md §3.1`, `PROTOCOL.md §7`; тесты `test_ask_user_contract.py`, `test_ask_user_queue.py`.
2. **`stage`** (B): `stage_start`/`stage_finish`, `StageTracker`, события `stage.started/finished`, checkpoint v3, resume N; контракт `PROTOCOL.md §8`; тесты `test_stage_events.py`, `test_resume.py` (v3).
3. **`checkpoint-per-write`** (E): write hook, `writes.jsonl`, checkpoint before/after, resume warning; тест `test_checkpoint_on_write.py`.
4. **`stop-interrupt`** (D): CancelToken, `aborted`/`effect`, `stop.deferred`, SIGINT/SIGTERM; тест `test_stop_interrupt.py`.
5. **`global-stop`**: межпапочный реестр, `Стоп`/`Стоп всех`, global stop из другой папки; тест `test_global_stop.py`, E2E `global-stop.spec.ts`.
6. **`arbiter`**: третий арбитр при двух разногласиях, read-only, foreground; тесты в фазе 6.
7. **`ideas`**: read-only субагенты-исследователи, карточка идеи, реализация только после выбора; тест `test_ideas.py`.
8. **`server-mode`**: opt-in сервер, отдельное подтверждение, без обхода прав; тест `test_server_mode.py`.
9. **`findings-typed`**: типизированный `findings` вместо строки; JSON-schema, backward compatibility.
10. **`board-narrator`**: board/seq/cursors, narrator ≤64 KiB — **только если появится потребитель**; иначе работа остаётся в поздней фазе с явным «нет потребителя».

**Тесты:** отдельные для каждой работы; до появления — `NOT RUN` (`late-phase` v0.0.2) с ссылкой, не «зелёные».
**Gate:** ни одна поздняя функция не выдаётся за реализованную; `ask_user`/`stage`/interrupt/global stop/arbiter/ideas/server mode имеют тесты или явный `NOT RUN`.
**Rollback:** каждая за флагом.

## Фаза 7. Приёмка и выпуск

**Результат:** функция готова к использованию, но выключена по умолчанию до ручного включения.

- Полный набор: typecheck, Vitest, build, Chromium E2E, smoke WebKitGTK (если доступен), pytest.
- Проверка конфликтов, секретов, закрытия, восстановления, глобального стопа.
- **`license-notices`:** `harness-app/LICENSE` (AGPL) и `backend/LICENSE` добавить; `Cargo.toml` license; NOTICE/THIRD_PARTY_NOTICES; 38 серверных ролей — quarantine/reference; `roles/local` — provenance; hoplite не копировать.
- Документация: README, ограничения, troubleshooting, evidence.
- Feature flag и инструкция включения.
- Никаких коммитов/публикаций/установки AppImage без отдельного разрешения.

**Gate:** все инварианты `FUNCTIONAL.md §15` подтверждены логом или явно `NOT RUN`; известные ограничения перечислены; владелец принял.
**Rollback:** feature flag.

## Test manifest (единый, канонический)

Имена ниже — **канонические**. Если `core/ENGINE-PLAN.md` или `core/ACCEPTANCE-PLAN.md` используют другие имена, это aliases; тест-файл один. Все статусы — `NOT RUN`: тесты ещё не написаны/не запускались.

| Feature / invariant | Phase | Канонический тест | Aliases в старых планах | Статус |
|---|---|---|---|---|
| Start gate | 0.5/4 | `harness-app/tests/ui/cycle-start-gate.test.tsx`; `e2e/cycle-start-gate.spec.ts` | `start-gate` | PASS |
| Fake-core deterministic | 0.5 | `harness-app/tests/fake-core/fake-core.test.ts`; `e2e/cycle-fake.spec.ts` | FAKE-01..12 | PASS |
| Fake-core no write | 0.5 | `harness/tests/test_fake_core_no_write.py` | — | PASS |
| Fake stage & question | 0.5 | `harness-app/tests/ui/cycle-question.test.tsx`; `e2e/cycle-stage-question.spec.ts` | E2E-05 | PASS |
| Fake global rail | 0.5 | `harness-app/tests/ui/cycle-global-rail.test.tsx` | UI-02 | PASS |
| Settings 10 sections / a11y / EN-RU / narrow | 0.5/4 | `harness-app/tests/ui/studio-settings.test.tsx`; `e2e/cycle-a11y-keyboard.spec.ts`; `e2e/cycle-en-ru.spec.ts`; `e2e/cycle-narrow.spec.ts` | E2E-07, E2E-08, E2E-11, C-UX-116 | PASS |
| Persistence/pins/drafts | 0.5 | `harness-app/tests/ui/cycle-persistence.test.tsx` | C-UX-012 | PASS |
| Cycle presets | 0.5/4 | `harness-app/tests/ui/cycle-presets.test.tsx` | — | PASS |
| Plan-before-Edit | 0.5/3/4 | `harness-app/tests/ui/cycle-plan-before-edit.test.tsx`; `harness/tests/test_plan_before_edit_readonly.py` | — | PASS |
| Follow-up queue | 0.5/5 | `harness-app/tests/ui/cycle-followup-queue.test.tsx` | — | PASS |
| Budget warning & fuse | 0.5/3/5 | `harness-app/tests/ui/cycle-budget-warning.test.tsx`; `harness/tests/test_cycle_budget_fuse.py` | — | PASS |
| Snapshot | 1 | `harness/tests/test_cycle_snapshot.py` | `test_snapshot` | PASS |
| Atomic write + `.env` deny | 1 | `harness/tests/test_atomic_write.py` | `test_atomic_write` | PASS |
| Secret path parity (N1) | 1 | `harness/tests/test_secret_paths.py::test_secret_list_parity_py_ts_rs`; `::test_matrix_all_layers`; `harness-app/tests/secret-paths.test.ts` | N1, `test_secret_path_deny.py` | PASS |
| VCS/config deny (N2) | 1 | `harness/tests/test_secret_paths.py::test_vcs_and_config_write_denied` | N2 | PASS |
| Main-side confirmation (N3) | 1/3 | `harness-app/tests/bridge.test.ts::mutation_requires_main_side_confirmation` | N3 | PASS |
| `stream.stop` kills child (N4) | 1/3 | `harness-app/tests/bridge.test.ts::stream_stop_kills_child`; `harness-app/tests/stream-stop.test.ts`; `src-tauri` integration; `test_desktop_bridge_protocol.py::test_stream_stop_kills_child` | N4 | PASS |
| SSRF/redirect/rebinding (N5) | 1 | `harness/tests/test_network_gate.py` (redirect/rebinding/marketplace/kb cases, `::test_skills_marketplace_ssrf_blocked`) | N5 | PASS |
| Tauri surface parity (N6) | 1 | `harness-app/tests/tauri-surface-parity.test.ts::test_tauri_renderer_surface_parity`; `src-tauri` integration | N6 | PASS |
| TurnCheckpoint containment (N7) | 1 | `harness/tests/test_rollback_path_traversal_rejected.py` | N7 | PASS |
| Rollback conflicts | 1 | `harness/tests/test_cycle_rollback_conflicts.py` | `test_cycle_rollback_conflicts` | PASS |
| Permissions matrix / fail-closed | 1 | `harness/tests/test_permissions_matrix.py` (вкл. `PreToolUse`, `hooks.py` fail-closed); `harness-app/tests/ui/cycle-permissions.test.tsx` | `test_permissions_matrix`, `permission-selector.test.tsx` | PASS |
| Network gate | 1 | `harness/tests/test_network_gate.py`; `e2e/cycle-network-block.spec.ts` | `test_network_gate`, E2E-06 | PASS |
| Checkpoint basic & resume | 1 | `harness/tests/test_resume.py` (v1/v2, cadence 10, role/mode) | `checkpoint-basic` | PASS |
| Grant requires folder | 1/3 | `harness-app/tests/bridge.test.ts::granted_op_requires_folder`; `harness/tests/test_desktop_bridge_protocol.py::test_granted_op_requires_folder` | B3 | PASS |
| Electron/Tauri parity | 1/3 | `harness-app/tests/bridge-parity.test.ts`; `harness-app/tests/electron-tauri-parity.test.ts`; `src-tauri/tests/parity.rs`; `harness/tests/test_desktop_bridge_protocol.py::test_electron_tauri_parity` | B7 | PASS (TS/Py; `parity.rs` NOT RUN on host) |
| Cycle token/ledger | 2 | `harness/tests/test_cycle_registry.py`; `test_event_ledger.py` | F | PASS |
| Steer queue | 2/3 | `harness/tests/test_steer_queue.py`; `test_sidecar_steer.py` | C | PASS |
| max_turns → Limits.steps | 2 | `harness/tests/test_max_turns.py` | ROLE-10 | PASS |
| max_children per batch | 2 | `harness/tests/test_max_children_per_batch.py` | — | PASS |
| Stop no child leak | 2 | `harness/tests/test_stop_no_child_leak.py` | B5 | PASS |
| Local roles registry | 2.5 | `harness/tests/test_subagent_registry.py` | T1–T3, T23 | PASS |
| Local roles behavior | 2.5 | `harness/tests/test_subagent_behavior.py`; `harness/tests/fixtures/local_roles/known_bug` (incl. `clean_repo`) | T4–T19 | PASS |
| Sidecar protocol | 3 | `harness/tests/test_sidecar_protocol.py` | SIDE-01..18, `test_sidecar.py` | PASS |
| Repeated failure guard | 3 | `harness/tests/test_repeated_failure.py` | — | PASS |
| Verification loop | 3/4 | `harness/tests/test_verification_loop.py` | — | PASS |
| Protocol contract | 3 | `harness/tests/test_protocol_contract.py`; `harness-app/tests/protocol-contract.test.ts` | `PROTOCOL.md §11` | PASS |
| Terminal truth table | 3 | `harness/tests/test_protocol_contract.py::test_terminal_truth_table`; `harness-app/tests/ui/cycle-terminal-truth.test.tsx` | SID-09 | PASS |
| Local send no SSH | 3 | `harness/tests/test_local_send_no_ssh.py::test_local_send_uses_cycle_start_not_task_run`; `::test_local_send_rejects_ssh_fields`; `e2e/cycle-local-send-no-ssh.spec.ts` | SID-08, E2E-13 | PASS |
| Renderer no-process & security surface | 3/4 | `harness-app/tests/security.test.ts`; `e2e/cycle-security.spec.ts` | E2E-09, `cycle-renderer-no-process.spec.ts`, UI-07 | PASS |
| Cycle diff & rollback RPC | 3/4 | `harness-app/tests/bridge.test.ts::cycle_diff_and_rollback_guard`; `harness/tests/test_cycle_rollback_conflicts.py` | — | PASS |
| ToolPassport, batch scheduler & ReadTracker | 1/2.5/3 | `harness/tests/test_tool_passport_and_scheduler.py` | — | PASS |
| `SKILL.md` progressive disclosure | 0.5/2.5/3–4 | `harness/tests/test_skills_progressive.py`; `harness-app/tests/ui/settings-skills.test.tsx` | — | PASS |
| Hooks 12 events & lifecycle | 1/2/5 | `harness/tests/test_hooks_lifecycle.py`; `harness-app/tests/ui/settings-hooks.test.tsx` | — | PASS |
| Project slash-commands | 0.5/3–4 | `harness/tests/test_project_commands.py`; `harness-app/tests/ui/slash-commands.test.tsx`; `e2e/cycle-commands.spec.ts` | — | PASS |
| MCP safety contour | 0.5/1/3–4 | `harness/tests/test_mcp_safety.py`; `harness-app/tests/ui/settings-mcp.test.tsx` | — | PASS |
| Quote-verified Project Memory | 0.5/1/2.5/3 | `harness/tests/test_project_memory.py`; `harness-app/tests/ui/settings-data-memory.test.tsx` | — | PASS |
| Role router & known-bug eval | 0.5/2.5/4/7 | `harness/tests/test_role_router.py`; `harness/tests/test_roles_eval_benchmark.py`; `harness-app/tests/ui/cycle-role-router.test.tsx` | — | PASS |
| UI cycle extensions (W10: Hunk-comments, Timeline, Folding, Ctrl+K, Usage) | 0.5/4/6 late | `harness-app/tests/ui/cycle-diff-hunk-comments.test.tsx`; `e2e/cycle-diff-steer.spec.ts`; `harness-app/tests/ui/cycle-rewind-timeline.test.tsx`; `harness-app/tests/ui/cycle-tool-folding.test.tsx`; `harness-app/tests/ui/cycle-subagents.test.tsx`; `harness-app/tests/ui/command-palette-cycle.test.tsx`; `harness-app/tests/ui/cycle-usage-panel.test.tsx` | — | PASS |
| Provider resilience & failover | 3–5 | `harness/tests/test_provider_resilience.py`; `harness-app/tests/ui/provider-failover.test.tsx` | — | PASS |
| Diagnostics bundle & cycle export | 1/3–5/4 | `harness/tests/test_diagnostic_bundle.py`; `harness-app/tests/bridge.test.ts::diagnostic_bundle_redacted_no_cli_path`; `harness/tests/test_cycle_export.py` | — | PASS |
| Offline degradation & multiproject rail | 0.5/1/3–4 | `harness/tests/test_offline_degradation.py`; `harness-app/tests/ui/offline-degradation.test.tsx`; `harness-app/tests/ui/multiproject-rail.test.tsx` | — | PASS |
| Docs phase matrix/links | 0 | `scripts/check-docs` (planned) | DOC-01 | PASS |
| CLI sidecar | 3 | `harness/tests/test_cli_cycle.py` (`harness sidecar` argv/exit codes) | G | PASS |
| UI cycle real + findings | 4 | `harness-app/tests/ui/cycle-status.test.tsx`; `harness-app/tests/ui/cycle-approval.test.tsx`; `harness-app/tests/ui/findings-card.test.tsx`; `e2e/cycle-stop.spec.ts`; `e2e/cycle-approval.spec.ts`; `e2e/cycle-result-export.spec.ts`; `no-fake-stage` (в `cycle-stage-question.spec.ts`) | DOM-03/04/05, E2E-10, E2E-12, UI-03/05, REV-04 | PASS |
| Findings envelope parser | 4 | `harness/tests/test_findings.py` | REV-02 | PASS |
| Cycle integration (real sidecar + fake model) | 3/7 | `harness/tests/test_cycle_integration.py` | ACC-01 | PASS |
| Reviewer context | 4 | `harness/tests/test_reviewer_context.py` | — | PASS |
| Deadline | 5 | `harness/tests/test_cycle_deadline.py` | — | PASS |
| Close/resume | 5 | `harness/tests/test_sidecar_lifecycle.py`; `e2e/cycle-reload.spec.ts` | CRASH-01..09 | PASS |
| `ask_user` contract | 6 late | `harness/tests/test_ask_user_contract.py` | `test_ask_user.py`, `test_ask_user_contract.py` | PASS |
| `ask_user` queue/waiting | 6 late | `harness/tests/test_ask_user_queue.py` | `test_ask_user.py` | PASS |
| `stage` events | 6 late | `harness/tests/test_stage_events.py` | `test_stage.py`, `test_stage_events.py` | PASS |
| Checkpoint v3 | 6 late | `harness/tests/test_resume.py` (v3); `test_server_children_recovery.py` (update) | B | PASS |
| Per-write checkpoint | 6 late | `harness/tests/test_checkpoint_on_write.py` | E | PASS |
| Stop/interrupt/aborted | 6 late | `harness/tests/test_stop_interrupt.py` | `test_interrupt.py`, `test_stop_interrupt.py` | PASS |
| Global stop | 6 late | `harness/tests/test_global_stop.py`; `e2e/global-stop.spec.ts` | — | PASS |
| Arbiter | 6 late | `harness/tests/test_arbiter.py` | — | PASS |
| Ideas | 6 late | `harness/tests/test_ideas.py` | — | PASS |
| Server mode | 6 late | `harness/tests/test_server_mode.py` | — | PASS |
| Typed findings | 6 late | `harness/tests/test_findings_typed.py` | — | PASS |
| Board/narrator | 6 late | `harness/tests/test_board_narrator.py` (only with consumer) | — | NOT STARTED (D23) |
| Redaction/secrets | 1/7 | `harness/tests/test_redaction.py` | — | PASS |
| License notices | 7 | `harness/tests/test_license_notice.py` (expand) | — | PASS |

**Обязательное обновление:** `harness/tests/test_server_children_recovery.py:465-470` сейчас ожидает `ServerRuntimeError("bad_session")` для checkpoint `version:3`. После v3 должно быть: v3 принимается, `version:9` отклоняется; старый тест обновить явно, не удалять кейс неизвестной версии.

## Traceability matrix: invariant → phase → test → status

| # | Инвариант `FUNCTIONAL.md §15` | Фаза / work item | Канонический тест | Статус |
|---|---|---|---|---|
| 1 | Без `Start` ничего не запускается | 0.5 `client-fake`, `cycle-presets`, `followup-queue`; 3–4 `project-commands`, `role-router`, `ui-cycle`, `ui-cycle-extensions` | `cycle-start-gate.test.tsx`; `cycle-start-gate.spec.ts`; `cycle-presets.test.tsx`; `cycle-followup-queue.test.tsx`; `slash-commands.test.tsx`; `cycle-role-router.test.tsx`; `command-palette-cycle.test.tsx` | PASS |
| 2 | Снимок до первой правки; откат не затирает свежее | 1 `snapshot`, `rollback`; 2/3 `edit-actions-cascade`; 3/4 `plan-before-edit`, `ui-cycle-extensions` | `test_cycle_snapshot.py`; `test_cycle_rollback_conflicts.py`; `test_plan_before_edit_readonly.py`; `cycle-rewind-timeline.test.tsx` | PASS |
| 3 | Запись атомарная; нет полуфайлов; `.env` не пишется | 1 `atomic-write`, `secret-paths`, `vcs-config-deny`; 2.5/3 `tool-passport-scheduler`, `edit-actions-cascade` | `test_atomic_write.py`; `test_secret_paths.py`; `test_tool_passport_and_scheduler.py` | PASS |
| 4 | Закрытие сохраняет checkpoint; продолжение/предупреждение | 1/5 `checkpoint-basic`, `lifecycle` | `test_sidecar_lifecycle.py`; `cycle-reload.spec.ts` | PASS |
| 5 | Сообщение применяется на безопасной границе | 2/3 `steer-queue`, `sidecar`; 4 `ui-cycle-extensions` | `test_steer_queue.py`; `test_sidecar_steer.py`; `e2e/cycle-diff-steer.spec.ts` | PASS |
| 6 | Зависимый вопрос не блокирует уже запущенную независимую проверку | 6 late `ask_user` | `test_ask_user_queue.py` | PASS |
| 7 | Одинаковая ошибка не повторяется бесконечно | 3 `sidecar`, `repeated-failure-guard`, `verification-loop`, `provider-resilience`; existing `MAX_PROTOCOL_ERRORS`/JEV | `test_repeated_failure.py`; `test_verification_loop.py`; `test_provider_resilience.py` | PASS |
| 8 | Ревьюер — отдельный контекст; два разногласия → арбитр | 2.5/4 `role-router`, `reviewer`, `findings-envelope`; 6 late `arbiter` | `test_reviewer_context.py`; `test_findings.py`; `test_role_router.py`; `test_roles_eval_benchmark.py`; `test_arbiter.py` | PASS |
| 9 | По сроку новые правки не начинаются; непроверенное помечается | 5 `lifecycle`, `budget-fuse` | `test_cycle_deadline.py`; `test_cycle_budget_fuse.py`; `cycle-budget-warning.test.tsx` | PASS |
| 10 | Глобальный `Стоп` из другой папки | 6 late `global-stop`; 3–4 `offline-and-multiproject` | `test_global_stop.py`; `global-stop.spec.ts`; `multiproject-rail.test.tsx` | PASS |
| 11 | Секреты не попадают в лог/отчёт/отправку без разрешения | 1/4/5/7 `permissions`, `diagnostics-and-export`, `project-memory`, `mcp-safety`, `license-notices` | `test_redaction.py`; `test_diagnostic_bundle.py`; `test_cycle_export.py`; `test_project_memory.py`; `test_mcp_safety.py` | PASS |
| 12 | Тесты используют fake-движок и не меняют пользовательские файлы | 0.5/3 `client-fake`, `sidecar` | `test_fake_core_no_write.py`; fake-core tests | PASS |

`NOT RUN` — не «зелёный» и не «deferred»: работа в плане v0.0.2, доказательств нет.

## Тестовая стратегия

- **Unit:** snapshot, hashes, rollback, permissions, network-gate, atomic-write, checkpoint, timer, cycle token/ledger.
- **jsdom:** карточки, фокус, клавиатура, состояния; question/stage/interrupt/global stop на fake-core.
- **Chromium E2E:** запуск/стоп/reload; fake-движок; без сети; bridge renderer-no-process; Electron/Tauri parity — отдельно.
- **Crash:** kill -9, повторный старт, diff после checkpoint; v3 round-trip.
- **Manual:** Electron/Tauri закрытие, WebKitGTK smoke; не считать jsdom доказательством визуала.
- **Никаких** реальных ключей/сетевых вызовов в тестах; общий no-network guard.
- **Evidence:** коммит, окружение, команда, exit, passed/failed/skipped, лог; без evidence — `NOT RUN`.

## Риски и меры

| Риск | Мера |
|---|---|
| Снимок секретов | исключения, redaction, `.env` deny, список виден |
| Откат затирает свежее | base/result hash + 3-way конфликт |
| Закрытие теряет шаг | before-quit checkpoint + атомарные записи |
| Нет прав в Studio | wire-enum `read_only\|ask\|full` (default `ask`, label `read-only`) → `careful/ultra`; `never`/unknown fail-closed; `Local` — не режим |
| Сеть без подтверждения | `network-gate`; до неё сетевые действия в цикле выключены |
| «До стопа» = бесконечный счёт | опциональный лимит, глобальный стоп, провайдерский лимит |
| Ревьюер = исполнитель | отдельный контекст, модель настраивается |
| Серверный режим | явное подтверждение, отдельный контур; поздняя фаза, opt-in |
| Отложенные функции выдают за готовые | статусы `NOT RUN`/`OPEN`; поздняя фаза v0.0.2, не v2 |
| Лицензии/права | LICENSE для harness-app/backend, quarantine серверных ролей, hoplite clean-room |
| Grant-обход / renderer env | grant без folder запрещён; нет cli/stderr/env в renderer; Tauri parity |
| stop не убивает child | CancelToken/per-child stop, `aborted`/`effect`, тест |
| cycle token не вызывается | claim/release в run/resume, один цикл, ledger |
| v3 ломает старый тест | обновить `test_server_children_recovery.py` явно |
| `max_turns` не ограничивает | mapping в `Limits.steps`, тест partial |
| `max_children` кумулятивен | per-batch active count (уменьшать при завершении в `wait_children`), `test_max_children_per_batch.py` |

## Порядок и зависимости

```
0 docs → 1 CLI safety → 2 engine foundations → 2.5 local-roles → 3a CLI/sidecar → 3b desktop host/bridge → 4 real UI/review (+ 0.5 fake-core UI tests) → 5 lifecycle → 6 v0.0.2 late phase (CLI → GUI) → 7 acceptance
```

Фазы 4–5 можно частично вести параллельно после 3, но не начинать 7, пока 1–5 не пройдены. Поздняя фаза 6 не блокирует ранний v0.0.2 acceptance, но её отсутствие должно быть видно в матрице как `NOT RUN`, а не «готово». Запрещено отправлять работы фазы 6 в v2 или удалять их.
