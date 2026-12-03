# Sqwidix v0.0.2 — глубокие reverse-findings

**Статус:** результаты пяти read-only исследователей по reverse-каталогам. Факты с `path:line`; догадки помечены `[Д]`. Это не разрешение копировать код: см. лицензии в §9. Связанные: `SCOPE.md`, `PROTOCOL.md`, `SECURITY-BLOCKERS.md`, `PLAN.md §Test manifest`.

## 1. ZCode 4.0.0

Источник: `/home/deck/Desktop/reversea/ZCODE-4.0.0-REVERSE-2026-11-30`.

1. **Host/CLI split.** Electron-host спавнит `zcode.cjs app-server --stdio`; агентская логика в CLI, host — окно, permission broker, scheduler (`00-FULL-REPORT.md:35-49`, `app-shell/REPORT-app-shell.md:25-53`). Подтверждает sidecar-архитектуру Sqwidix.
2. **Фазовый ход.** 9 фаз + цикл 19 шагов, дренаж фоновых результатов в steer (`core/REPORT.md:29,37-66`). В Sqwidix `loop.py` линейный; явные фазы упростят stop/resume.
3. **Субагенты.** Фоновые, `maxTurns≈4`, вложенность выключена, два system-сообщения с cache, «агент не даёт согласия» (`core/REPORT.md:289-300`). Берём это как **дефолт фонового субагента**, не потолок роли: `max_turns` настраивается, сложные роли — foreground/эскалация.
4. **Tool-контракты.** 59 контрактов, поля `readOnly/destructive/concurrentSafe/riskLevel/resultBudget/timeout` (`tools/REPORT.md:10-13`, `tool-contracts.md:9-16,26-37`). Scheduler: 10 параллельно, destructive — никогда. Берём поля, не 59 инструментов.
5. **Permissions.** 11 enum, решения `allow_once|allow_session|allow_project|allow_switch_guarded|deny`, feedback модели; `auto` reserved; subagent-запрос идёт родителю (`core/REPORT.md:305-317`, `design/FLOWS.md:145-162`). Маппим на `read_only|ask|full` + session/project scope.
6. **SKILL.md.** Парсер читает `name,description,when_to_use,license,metadata`; `allowed-tools` не поддерживается; listing-бюджет 20k, sha256-дельта; сканер плагинов не рекурсивен (`plugins/REPORT.md:119-137`, `skills-index.md:4-6`). В Sqwidix делаем свой безопасный парсер (`dir_fd+O_NOFOLLOW`), детерминированное усечение 20k на границе слова, `sha256` trust-манифест на `SKILL.md` + `linked_files` и запрет эскалации через `allowed-tools`.
7. **Hooks.** 7 событий, command/process, строгий JSON, `onError`, workspace-trust по sha256 (`plugins/REPORT.md:313-331`, `hooks-commands.md:18-68`). В Sqwidix: фаза 1 закрывает B1 (fail-closed, `env_clear()`, перепроверка `updated_input`), фаза 5 (`LIF-06`) расширяет до 12 событий, выход `2` перекрывает JSON `allow`, а `Settings → Hooks` ревьюит хэш декларации.
8. **Compaction/checkpoint.** Reserve `min(maxOut,max(21k,8% window))`, microcompact keep-5, групповой хвост, retry prompt-too-long; checkpoint на успешный Write/Edit; rewind safe/unsafe (`externalModified`, `bashIgnored`), блокировка при running (`core/REPORT.md:225-281,341`, `FLOWS.md:350-359,578`).
9. **UX.** 18 tool-карточек, permission-карточка, subagent row, аватары по хэшу имени (`00-FULL-REPORT.md:305-333`). Берём семантику, не 415 токенов/1146 иконок.
10. **Не переносить:** marketplace/plugins, ToolSearch/session-control, scheduler+SQLite 25 таблиц, i18n 7849 ключей, CUA/mobile/bots.

## 2. Hermes

Источник: `/home/deck/Desktop/reversea/hermes-reverse/repo`.

1. **Phase loop.** `_run_conversation_turn` (`agent/conversation_loop.py:1640`), условие `max_iterations + iteration_budget + grace call` (`:1745`), `_LoopState` (`:1455`); фазы возвращают verdict-датаклассы; tool-call row фиксируется до side effects (`turn_tool_round.py:49,130-133`).
2. **3-tier prompt.** stable/context/volatile (`system_prompt.py:738,801`), skills index в volatile (`:787`), `reconstruct_static_prefix` только при `stored.startswith(static)` (`:837`); 4 cache breakpoints (`prompt_caching.py:345-376`).
3. **Tool registry.** Саморегистрация при import, AST+диск-кэш по `(mtime_ns,size)` (`tools/registry.py:121-176`), `check_fn` TTL 30 s/grace 60 s (`:258-262`), plugin override opt-in (`:613`), gate в `get_definitions` (`:878`).
4. **State.** `SCHEMA_VERSION=32`, `executescript + _reconcile_columns` на writable open; сообщения tri-state live/summarized/rewound (`hermes_state_messages.py:57,73,882`).
5. **FTS.** base/trigram/CJK external-content индексы; tool rows ≤8192; corruption → `_fts_stale` + LIKE (`hermes_state_fts.py:42-95`, `hermes_state_search.py:1214-1310`).
6. **Compression.** `SUMMARY_PREFIX`/end marker, дефолты 0.50, protect 3/20, anti-thrash cooldowns (`agent/context_compressor.py:258,508,2813,2300-2316`).
7. **Skills/дети.** В промпте только `name:description`, полный `SKILL.md` через `skill_view` + `linked_files` (`tools/skills_tool.py:613,662`), повторный `skill_view` в сессии привязан к `(agent_id, context_epoch, name, sha256)` и сбрасывается при `_compact()`; дети `skip_context_files=True, skip_memory=True` (`tools/delegate_tool.py:298`).
8. **Stop/resume и Memory.** Turn lease + watchdog (`turn_facade_lease.py:35`), interrupt/steer/redirect (`interrupt_control.py:160`), recovery по `active_turn_token` (`gateway/run_shutdown.py:872`), at-least-once ledger (`delivery_ledger.py:39,264`), memory lock+atomic rename (`memory_tool_store.py:177-180,707-712`) — в Sqwidix берём замороженный снимок проверенной памяти на старт хода/`context_epoch`, защиту от ручного дрейфа без тихого затирания и `repeated-failure-guard` (2 отказа записи за ход).

Для Sqwidix: границы фаз/verdict, stable/context/volatile, role registry с пересечением прав, tri-state журнал, cycle token/ledger для close, ленивый `skill_view`. Не тащить platform adapters/MCP/browser/approvals/cron.

## 3. Antigravity

Источник: `/home/deck/Desktop/reversea/antigravity-re`.

1. **Архитектура.** Electron main — оболочка/мост, Go LS — мозг, swarm-sidecar — read-only проекция (`REPORT.md:49,188-192`); board — `brain/<coord>/.system_generated/swarm/{board.jsonl,members.json}` (`UI-SWARM-REPORT.md:137-149`), sidecar board не пишет (`:195-199`).
2. **Состояния.** `killed → waiting по transcript.idle → working` (`:151-156`); `wake_mode` не состояние (`:158`); `turnEnded` — финальный reply без tool_calls или `swarm_wait` DONE (`:160`); `stopped` надо показывать явно.
3. **Board.** append-only `seq`, курсоры `last_read_seq/last_nudged_seq`, `@name/@all/@#channel`, `mentions_only`, `since` = реально увиденный seq (`:166-177`). В Sqwidix board-файла нет. Для v0.0.2 это не блокер: board/seq/cursors и narrator — **v0.0.2, поздняя фаза**, берутся только при появлении потребителя; в раннем v0.0.2 достаточно event log sidecar.
4. **Monitor.** cron `*/3`, `IsDaemon`, 1 пост/тик, анти-спам 3 тика, dormant после 5 тихих (`:179-187`). Механику берём, интервал — нет.
5. **Narrator.** `view.json` закрытые enum, ≤64 КБ, atomic `.tmp`+`mv`; iframe `default-src 'none'`, `sandbox=allow-scripts`, READY/RENDERED/ERROR/NAVIGATE/FEEDBACK, действия только при `userActivation` (`:188-194,211-216`). В Sqwidix — **v0.0.2, поздняя фаза**, только если появится потребитель; в раннем v0.0.2 не обещается.
6. **Роли.** coordinator + workers + верификаторы 1 на 2–4, публичный brief (`REPORT.md:61`); `invoke_subagent` — отдельный runtime; browser/browser-vision умирают с родителем (`:218-240`).
7. **Loopback.** bind `127.0.0.1`, peer-check, `Host`, constant-time Bearer, токен через stdin (`hostBridgeServer.js:55,120-141,162`); SSH-окна `localOnly` (`ipcHandlers.js:115-122`); storage gate — «convenience, not security boundary» (`computer/gate.js:20-22`).
8. **Не переносить:** pinned-серт без fallback, cloud-only Jetski (139 RPC/OAuth), 220-МБ непрозрачное ядро, renderer-writable флаги как авторизацию.

## 4. Claude / Codex / ZCode REVERSES

Источник: `/home/deck/Desktop/reversea/REVERSES-2026-10-19`.

1. **Hooks.** 33 события (`CLAUDE/HARNESS/protocol-2.1.303/data/hooks.json:30-64`), каденция session/turn/tool (`CLAUDE/SKILLS/docs-raw/hooks.md:17-72`); текущий Harness — 4 события и cap 8 (`hooks.py:21-22`); транспорт command/http, runtime 8 типов, таймауты 600/30/1.5 s, exit 2 = block (`hooks.json:5-23`). Взять 12 ключевых (фаза 5 `LIF-06`; фаза 1 B1): `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `PostToolUseFailure`, `PermissionRequest`, `PermissionDenied`, `Stop`, `SubagentStart`, `SubagentStop`, `PreCompact`, `SessionEnd` с per-`agent_id` cap `3` для `Stop`, `5000 ms` close-budget для `Stop`/`SessionEnd` и запретом обхода `confirm`/`hard floor` через `PermissionRequest`/`PreToolUse` `allow`.
2. **Permissions.** 7 записей, 6 cli_choice, `bubble` внутренний (`permissions.json:3-41`); порядок `deny → ask → static checks → allow → mode → classifier/UI → PreToolUse`; hook allow не отменяет deny/ask (`:66-74`).
3. **SKILL.md.** Agent Skills требует `name+description` (`FORMAT.md:33-40`); Claude ~17 полей, `allowed-tools` — grant на ход, не ограничение (`:57,101`); Codex требует `description`, name ≤64, берёт имя каталога, чинит prose YAML (`codex-rs/skills/src/parser.rs:4-92`); прогрессивное раскрытие ~100 токенов метаданных → тело <5000 токенов/500 строк (`:129-137`).
4. **Subagents.** Markdown+YAML, 16+ полей, приоритет managed > `--agents` > project > user > plugin (`sub-agents.md:162-168,304-324`); Codex-роли TOML (`agent_role_config.rs:6-21`). Для Sqwidix роль = prompt+tools+model+permissionMode.
5. **Model routing.** per-invocation > frontmatter > `CLAUDE_CODE_SUBAGENT_MODEL` > main (`sub-agents.md:363-368`).
6. **Lifecycle/compaction.** окно 200k, порог `window−13000`, warn −20000, block −3000, retry 500ms/32s/25%/10 (`protocol.json:197-213`); ZCode microcompact keep-5 + `preservedSegment` (`ZCODE/HARNESS/REPORT.md:161-217`).
7. **Plugin indexes.** marketplace Git + `.claude-plugin/marketplace.json` 315 official/2283 community; подписи нет, целостность sha256/commit (`MARKETPLACE.md:7,19,164`). В Sqwidix удалённый маркетплейс `skills.search` выключен в v0.0.2 (`SCOPE.md`); используется только локальный/проектный индекс с `sha256` trust-манифестом.

## 5. deepseek-harness / hoplite

Источник: `/home/deck/Desktop/reversea/deepseek-harness-master`, `/home/deck/Desktop/reversea/hoplite-re`.

1. **deepseek-harness, MIT.** Дерево плагинов Cordis; profile → bundle → patch; патч адресует строку по id (`docs/architecture.md:15,17,19,25`). Preset — декларативный список дочерних плагинов с ревизиями; presets не security sandbox (`packages/preset/agent-preset-registry/README.md:56,60,99`).
2. **Preset standard.** persona-prefix, agent-instructions, bash/pwsh через `!!js`, skills, plan-mode isolate, compaction pruner 8192/4096/1024, delegation spawn/fork/workflow (`packages/bundle/web-app/presets/standard.patch.yml:10-114`).
3. **Persona.** Две system-секции, `complete` подавляет всё, `includeRuntimeContext` (`packages/preset/persona/src/index.ts:54-66`).
4. **Lifecycle.** turn = 0+ шагов, step = один запрос; durable session, live agent, capability; waterfall hooks; «model-visible means logged» (`docs/agent-lifecycle.md:24-80`, `docs/architecture.md:73-75,87,136`).
5. **ToolDefinition.** Обязательная output-схема; `execute/timeoutMs/present*` host-only, не уходят в модель; presenters чистые для replay (`docs/subsystems/tools.md:11,27-40,63-70,92-109`).
6. **Subagent.** Единый activation API, capabilities `agentPreset/depthLimit/outputSchema`, delivery `parent|caller`; spawn независимый preset, fork наследует (`docs/subsystems/subagent.md:9,30-37,56-57,148`).
7. **Conversation/UI.** `ConversationNodeDefinition` сворачивает события; 4 режима transcript; approval — scoped interaction (`docs/subsystems/conversation.md:11,15,20,54`; `presentation-policy.ts:8-50`; `ui-approval/README.md`).
8. **hoplite — лицензии нет.** `LICENSE/COPYING` отсутствует, `private:true`; reconstructed frontend — производные production-бандла, API_MAP/openapi — снимок живого сервиса. Код/схемы не копировать; только clean-room паттерны (SSE/reconnect, SandboxProvider, semantic tokens).

## 6. Сводка: что берём в Sqwidix

### Архитектура
- CLI/ядро отдельно от UI; постоянный local sidecar; JSONL.
- Фазовый ход, turn lease/cycle token, at-least-once ledger для close/resume.
- Tool-контракты (ZCode 4.0 + deepseek-harness) с `readOnly/destructive/concurrentSafe/riskLevel/resultBudget/timeout`; destructive не параллелить. `resultBudget` задаётся per-tool (head-biased для `read`/`search_files`, tail-biased для логов), крупные выводы уходят в артефакт по `artifact_id` без абсолютных путей хоста, `PostToolUse` укладывается в общий `_budget` + `untrusted()`, а host-поля (`timeoutMs`/`concurrentSafe`/`present*`) изолируются от модели.

### Роли/субагенты
- Роль = `prompt: body` (без `prompt_file`) + `tools` + `model` + `permissionMode` + `read_only` + `inject_agents` + `can_ask_user` + `max_turns`. Битый frontmatter/неизвестная роль — явная ошибка, без молчаливого fallback.
- Приоритет: `per-invocation > role > project > main` (валидация по списку моделей проекта; замена `mini_route`); модель `inherit` по умолчанию.
- Критики/клиенты read-only, не задают вопросы (`can_ask_user: false` проверяется и на root-запусках); отдельный adversarial.
- **Типизированный структурированный выход и разделение отчёта (deepseek-harness):** `ChildReport.report` (и выходная схема `findings`) отделяется от `limitations`, причины остановки и служебной диагностики; в истории родителя уведомление рантайма о завершении ребёнка маркируется отдельно от сообщений агента, а проваленная валидация схемы даёт `unparsed`/ошибку, не «успех».
- Board/seq/cursors для субагентов; `Active/Completed/Stop`; результаты независимы. Board/seq/cursors — **v0.0.2, поздняя фаза**, только при появлении потребителя.
- Реестр ролей — **один** источник `roles/local/*.md`, подключённый во всех runtime call sites: `children.py:15/67`, `loop.py:190,258,438,813,838,847,929`, `server_children.py:113,126-151`, `server_runtime.py:41`, `cli.py:176,701,1225`, `offline_worker.py:73,246` (без `parity_client.py:95`). `max_turns` роли → `Limits.steps` (`steps` → `partial`); `background:true` — очередь до `wait_children`, не параллельный запуск; `max_children` — per-batch счётчик.

### Права
- `deny → ask → static checks → allow → mode → hook`; hook не отменяет deny/ask. Это **ориентир из reverse**, не текущий engine: сейчас `allowlist → danger/secret → confirm → JEV → PreToolUse` (`loop.py:697-760`), режимы `ultra/careful/smart/always/never` (`safety.py:16`).
- `read_only|ask|full` + session/project scope — целевой UI; mapping на engine (`careful`/`ultra`, allowlist) — `FUNCTIONAL.md §6`.
- Двухступенчатое сужение (Claude + deepseek-harness): пересечение роли/проекта/родителя с вычитанием запрещённых действий до разрешённых; `read_only` вычитает `write`, все `browser_*`, `web_*` и MCP (`READ_ONLY_TOOLS = {"read","search_files","skill_view","code_search","wait_children"}`, `D29`), `can_spawn: false` вычитает `spawn`/`wait_children`. Сеть — отдельный `network-gate`.
- Анти-инъекционная граница (ZCode 4.0 + Claude): сообщения других агентов, файлы (`read`/`search_files`/артефакты), `AGENTS.md`, `SKILL.md` и `findings` (для `implementer`) оборачиваются в экранированный `<untrusted_content>` вне `role:"system"` и никогда не дают согласия пользователя или смены прав.

### Skills/hooks
- **Прогрессивное раскрытие скиллов (`0.5 fake` | `1..5 core` фазы 1, 2.5, 3–4):** в `context/volatile` после `messages[0]` идёт только компактный каталог `name+description` (бюджет `~20k` символов с усечением на границе слова); полное тело `SKILL.md` (без frontmatter/`allowed-tools`) и `linked_files` читаются лениво через `skill_view` (входит в `READ_ONLY_TOOLS` и `ToolPassport`) вне `role:"system"` в `<untrusted_content>` с проверкой `dir_fd+O_NOFOLLOW+st_nlink==1+st_dev+NFKC`, `secret_paths` deny, `redact()` и `sha256` trust-манифестом в app-data (на `SKILL.md` и каждый `linked_path`); кэш повторного чтения привязан к `(agent_id, context_epoch, name, sha256)` и сбрасывается при `_compact()`; `allowed-tools` не считается песочницей и не расширяет права.
- **Локальные/проектные Slash-команды и MCP (`0.5 fake` | `1..5 core` фазы 1, 3–4):** `.harness/commands/*.md` без inline-shell, с `$1..$N`/`--key=value` в `<untrusted_content>` (1..20k UTF-8 байт), `sha256` trust, обязательным предпросмотром, `role` из `roles/local/*.md` и `max_permission` (без `permission_floor`; `/audit` → `read_only`; `run_in: task` без SSH). MCP — строгая схема конфига, write-only/маскированные секреты (`B4`), `env_clear()`, `stdio` в отдельной `pgid` + `killpg(-pgid)`, `http`/`Test connection` через `N5`, default-deny tool allowlist, паспорт `mutating/high/concurrentSafe:false/destructive:true` и запрет обхода `read_only`/`Plan-before-Edit`/`PermissionCard` через `readOnlyHint:true`. Удалённый маркетплейс `skills.search` выключен в v0.0.2 (`SCOPE.md`).
- **Hooks (`1..5 core`: фаза 1 B1, фаза 2 lock, фаза 5 `LIF-06` 12 событий):** fail-closed (`onError: block` для `PreToolUse`/`Permission*`/`UserPromptSubmit`), exit `2` = безусловный block (`stderr` redacted ≤ 1 KiB), чистый `env` (`env_clear()`), `start_new_session=True` + `killpg(-pgid)`, per-`agent_id` `HookEngine` + cap `3` для `Stop`, `5000 ms` close-budget для `Stop`/`SessionEnd`, `PermissionRequest`/`PreToolUse` `allow` никогда не пропускает `confirm`/`hard floor`, `PreToolUse.updated_input` перепроходит валидацию + `secret_paths/N2` + перерисовку `label`, `additional_context` идёт через `redact() → _budget → <untrusted_content>`, trust проекта по `sha256` (HTTP-хуки запрещены или через `N5`).

### Контекст/состояние
- **3-слойный промпт-кэш и изоляция детей (Hermes):** `messages[0]` заморожен (`stable`), `context`/`volatile` вынесены в отдельное сообщение после `messages[0]`; для `read_only`/независимых субагентов `Shared.memory = None`, а `ReadTracker` ключуется по `(agent_id, context_epoch)` (без общего `Shared.read_tracker`).
- **Quote-Verified Project Memory (`0.5 fake` UI | `1..5 core` фазы 1, 2.5, 3):** `facts.json` (`0600`), отдельный `ActionSpec` (запрещён в `permission:"read_only"` для `root` и `read_only` субагентов), `dir_fd+O_NOFOLLOW+st_nlink==1+st_dev+NFKC`, исключения `secret_paths` (без `read-allowlist`) + `is_vcs_or_config_path` (`N2`), `len(quote.strip())>=8` + `file_sha256`, `redact()` на **обоих** `quote` и `summary` + экранирование `</untrusted_content>`. Замороженный снимок подаётся на старт хода/`context_epoch`, при изменении файла/`fs_epoch` факты переходят в `stale` (скрыты от модели, видны в `Settings → Data` с повторным `redact()`), `repeated-failure-guard` срабатывает на 2 отказах записи за ход.
- **Групповая микрокомпакция `keep-5` и `prompt_too_long` (ZCode 4.0 + Hermes):** удаление целыми парами `(assistant action + observation)` с сохранением 5 последних групп, защита `steer`/`restore`/`preservedSegment`, сброс `context_epoch`, порог в токенах с резервом + cooldown при неэффективном сжатии, а при `HTTP 400/413` (`prompt_too_long`) — emergency compact + 1–2 retry вместо падения в `model_error`.
- checkpoint после успешного Write/Edit (поздняя фаза); safe/unsafe rewind (`Safe/Unsafe/Ignored`); блокировка при running.

### UX
- Permission-карточка; subagent row; narrator view ≤64 КБ (**v0.0.2, поздняя фаза**); sandbox iframe; userActivation.
- Не тащить 18 tool-карточек и 1146 иконок; семантика важнее.

## 7. Ограничения реализации, которые нельзя потерять

- **Cycle token/ledger:** один активный цикл на проект, at-least-once ledger, `seq`/`event_id`; `run`/`resume` обязаны вызывать claim/release; сейчас `harness/cycle.py` нет.
- **Stop:** graceful завершает tool; interrupt — поздняя фаза, `stop.deferred` при неразрешимом tool, `aborted`/`effect`; `stopped` не success.
- **Checkpoint durability:** `Session.write_checkpoint` атомарен, но cadence 10; per-write/journal — поздняя фаза; второго `checkpoint.json` нет; `test_server_children_recovery.py:465-470` обновить под v3.
- **Roles:** registry во всех runtime call sites (`children.py`, `loop.py:190,258,438,813,838,847,929`, `server_children.py:113,126-151`, `server_runtime.py:41`, `cli.py:176,701,1225`, `offline_worker.py:73,246`; `parity_client.py:95` — не runtime call site), `max_turns`→`Limits.steps`, `background` — очередь до `wait_children`, `max_children` — per-batch (вместо кумулятивного).
- **Test manifest:** `PLAN.md §Test manifest`; все статусы `NOT RUN`, пока нет лога.
- **Security blockers:** `SECURITY-BLOCKERS.md §1` B1–B7 — gate до live writes.

## 8. Что не берём

- Удалённый маркетплейс/plugins (`skills.search`, произвольные URL), 33 hook-события, JS-REPL и 59 инструментов ZCode.
- Авто-коннект workspace-MCP/хуков без `sha256` trust-gate, доверие к `readOnlyHint: true` и вставка изменяемой памяти/скиллов в `messages[0]` (`role:"system"`).
- Scheduler + SQLite 25 таблиц, i18n 7849, CUA/mobile/bots.
- Молчаливый пропуск ошибок схемы frontmatter и тихую автоподстановку ролей (`cli --role` → `lead` / `coder`).
- `prompt_file` как второй источник промпта, передачу фронтенду сырых путей/argv и `allowed-tools` скилла как «песочницу».
- Gateway FIFO/leases целиком; для локального sidecar — упрощённый cycle token/ledger (`flock`+`owner_nonce`, без перехвата по heartbeat).
- Cloud-only Jetski, pinned cert без fallback, 220-МБ opaque core, сырой HTML в UI.
- Renderer-writable флаги как авторизацию.
- Код и проприетарные схемы `hoplite-re` без подтверждённой лицензии.

## 9. Лицензии, права и clean-room

- **harness (Python)** — MIT (`harness/LICENSE`, `harness/NOTICE`); при копировании кода сохранять copyright notice. NOTICE уже фиксирует Hermes как reference без копирования кода.
- **harness-app** — AGPL-3.0-or-later (`harness-app/package.json:7`); **файла LICENSE/COPYING нет** — до релиза добавить полный текст; UI-код нельзя переносить в MIT-часть без проверки совместимости и отдельного решения. `src-tauri/Cargo.toml` без license.
- **backend** — AGPL-3.0-or-later (`backend/pyproject.toml:5`); **файла LICENSE/COPYING нет** — добавить или явно не распространять.
- **roles/*.md** — серверные промпты с `source: backend/swarmdeck/agents/prompts/...` (`roles/manifest.json`, 38 записей). Права не подтверждены как MIT; это **quarantine/reference**: не выдавать за собственную разработку, не публиковать, не копировать в `roles/local`. Локальные `roles/local/*.md` пишутся заново.
- **roles/rooms/self-dev/*** — отдельный flow, права не подтверждены; не копировать в `roles/local`.
- **deepseek-harness** — MIT: код можно с copyright notice; vendored проверить `THIRD_PARTY_NOTICES.md`/NOTICE.
- **hoplite** — лицензии нет (`LICENSE/COPYING` отсутствует, `private:true`): только clean-room паттерны (SSE/reconnect, SandboxProvider, semantic tokens), не код/схемы/API-карты.
- **Остальные reverse-отчёты** — исследование поведения; код не копировать без отдельной проверки лицензии.
- **Правило clean-room:** запись «источник, лицензия, что взято, кто проверил, дата» до копирования; без записи код не попадает в репозиторий. `unknown`/отсутствие записи — запрет копирования.

## 10. Закрытые решения и заметки (синхронизировано с `DECISIONS.md §6`)

1. **Hook-события (`LIF-06`):** 12 событий (4 в `hooks.py` сейчас); HTTP-хуки запрещены в v0.0.2 (`D28`).
2. **Board/seq (`D23`):** ранний v0.0.2 — event log; board/narrator — v0.0.2, поздняя фаза, `NOT STARTED` до появления потребителя.
3. **Checkpoint (`6 late`):** ранний v0.0.2 — cadence 10 шагов + graceful close; per-write — `checkpoint-per-write`, **v0.0.2, поздняя фаза** (`atomic-write`).
4. **Владение ролью (`D13`, `D20`):** `roles/local/*.md` + отдельный `roles/local/manifest.json`; starter-роли в UI редактируются только через `Duplicate`; `roles/manifest.json` остаётся серверным/quarantine.
5. **Минимальный tool-set для критиков (`D29`):** в engine нет `shell` (T-32); критики — `READ_ONLY_TOOLS` (+ сеть только после `network-gate`, MCP запрещён).
6. **`skill_view` (`EXT-01`):** в базовый контекст идёт только компактный каталог `name+description`; полное тело `SKILL.md` (без frontmatter/`allowed-tools`) загружается по требованию вне `role:"system"` в `<untrusted_content>` с проверкой `O_NOFOLLOW` и `sha256`.
7. **Producer `stage` и `ask_user` (`D16`):** engine-действия (`stage_start`/`stage_finish`, `ask_user`) + sidecar-события (`PROTOCOL.md §7–§8`); UI fake-core в `0.5` не ждёт engine.
8. **Обновление `test_server_children_recovery.py:465-470`:** v3 принимается, v9 отклоняется; обновить вместе с `test_resume.py`.
