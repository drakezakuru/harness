# Аудит 0.1.3.2 — OpenAI Codex CLI и Google Gemini CLI

**База разбора:** `2f3ccc2` (v0.1.3-work). **Дата:** 2026-12-11.
**Метод:** read-only клоны, код харнессов не исполнялся, их CLI не запускался, ничего не устанавливалось.
Все цифры — из машинных источников: SHA клонов, пути файлов, строки исходников, снятые экраны
(`shots/`). Живых прогонов моделей не было.

| Харнесс | Репозиторий | Лицензия | Commit SHA клона | Дата коммита | Размер |
|---|---|---|---|---|---|
| OpenAI Codex CLI | `https://github.com/openai/codex` | Apache-2.0 (`LICENSE`) | `55616cb8eac4e7e05162eed041442bc3e6854fba` | 2026-12-11 | 175 MB |
| Google Gemini CLI | `https://github.com/google-gemini/gemini-cli` | Apache-2.0 (`LICENSE`) | `3b93d2adadb078e516eb71c51b97d5150ff05c15` | 2026-12-10 | 138 MB |

Клоны: `/home/deck/.cache/harness-research-2026-12/codex` и `/home/deck/.cache/harness-research-2026-12/gemini-cli`.
Документация Codex в репозитории — заглушки по 3 строки (`codex/docs/*.md`, например `docs/exec.md`),
все ссылки уходят на `developers.openai.com/codex`, который отдаёт 308 на `learn.chatgpt.com`.
Поэтому аудит Codex опирается на исходники `codex-rs/` с точными путями; официальные экраны взяты
из TUI-снапшотов репозитория (машинно сгенерированный текст интерфейса).
Документация Gemini CLI в репозитории полноценная (`gemini-cli/docs/`), ключевые файлы скопированы в `shots/`.

Обозначение «у нас» — `harness/src/harness/` из этого worktree; ссылки на контракт —
`docs/harness/КОНТРАКТ-ПОВЕДЕНИЯ.md`. Происхождение идей — `docs/harness/ИСТОЧНИКИ-ИДЕЙ.md`;
этот аудит её не дублирует, а расширяет предметно (связь — в `PROPOSALS.md`, раздел
«Связь с ИСТОЧНИКИ-ИДЕЙ.md»).

---

# 1. OpenAI Codex CLI

## 1.1 Интерфейс

**Поверхности.** TUI на Rust (`codex-rs/tui`), headless `codex exec`, `codex review`, интерактивный
`codex`/`codex resume`, экспериментальный `codex app-server` (JSON-RPC), Desktop app (macOS/Windows),
IDE-контекст через `/ide`.

**Состояния TUI.** Чат-виджет с историей, модалка одобрения команды, попап разрешений, попап выбора
модели, статус-строка, попап слэш-команд, keymap-редактор, Vim-режим композера, «raw scrollback»
для копирования, тема, «terminal pet» (`/pets`), фоновые терминалы (`/ps`, `/stop`), экспорт
транскрипта в Markdown (`/export`).

Снятые экраны (официальные снапшоты репозитория, `shots/`):

- `codex-approval-modal-exec.snap` — модалка одобрения команды: вопрос, причина от модели,
  сама команда и три варианта:
  ``1. Yes, proceed (y)``, ``2. Yes, and don't ask again for commands that start with `echo hello world` (p)``,
  ``3. No, and tell Codex what to do differently (esc)``.
- `codex-approvals-selection-popup.snap` — «Update Model Permissions»: `Ask for approval` (правка
  workspace и команды; интернет и правки вне workspace — с одобрением) против `Full Access`
  («Use with caution: Codex can edit files outside this workspace and access the internet without approval»).
- `codex-status-widget-and-approval-modal.snap` — статус-виджет вместе с модалкой.

**Клавиатура.** Полноценная keymap-система: `tui/src/keymap.rs`, `tui/src/keymap/bindings.rs`,
`tui/src/keymap/chords.rs`; `/keymap` переназначает шорткаты; `/vim` включает Vim-режим;
undo/redo — только в композере (`tui/src/bottom_pane/chat_composer/edit_history.rs`), не в истории
разговора. В модалке одобрения: `y`/`p`/`esc`, подтверждение — Enter.

**Слэш-команды.** `tui/src/slash_command.rs` — около 65 команд, порядок в попапе задан вручную
(«more frequently used commands should be listed first»). Группы: модель и режим
(`/model`, `/presets`, `/permissions`, `/plan`, `/goal`, `/experimental`), сессии
(`/new`, `/resume`, `/fork`, `/archive`, `/delete`, `/rename`, `/clear`, `/compact`, `/recap`,
`/rollout`), агенты и расширения (`/agents`, `/subagents`, `/skills`, `/plugins`, `/apps`, `/mcp`,
`/hooks`, `/memories`, `/init`, `/import`), рабочая папка (`/cd`, `/pwd`, `/diff`, `/worktree`,
`/mention`), наблюдение (`/status`, `/usage`, `/warnings`, `/debug-config`, `/title`, `/statusline`,
`/theme`, `/raw`, `/copy`, `/export`), прочее (`/ide`, `/voice`, `/side`, `/btw`, `/daemon`, `/rc`,
`/ps`, `/stop`, `/pets`, `/logout`, `/feedback`, `/quit`, `/exit`, `/test-approval`, `/dot`).
`/undo` в списке **нет** — откат разговора не предусмотрен.

**CLI-команды.** `cli/src/main.rs:142-227`: `agents`, `exec` (alias `e`), `review`, `login`,
`logout`, `mcp`, `plugin`, `app-server`, `remote-control`, `app`, `completion`, `update`, `doctor`,
`sandbox`, `debug`, `execpolicy` (скрытая), `resume`, `queue`, `archive`, `delete`, `migrate-rollouts`,
`migrate-nfs-db`, `unarchive`, `fork`, `responses-api-proxy` (скрытая), `exec-server`, `features`.
Скрытые: `tcp-tunnel`, `git-credential`.

**Что видно в headless.** Текст в stdout (человеческий формат), либо JSONL при `--json`;
диагностика — в stderr; `-o/--output-last-message` пишет последнее сообщение агента в файл.

**У нас.** Две основные поверхности — `sqwidix run` (headless) и `sqwidix chat` (REPL), плюс
опциональный тонкий web и приватная панель (`harness/src/harness/surfaces.py`, снято в
`shots/ours-surfaces.txt` и `ours-surfaces.json`). Экранов у нас меньше: 23 top-level команды
(`shots/ours---help.txt`) и 15 слэш-команд чата плюс `/quit`=`/exit` (`shots/ours-chat-slash-help.txt`). Вместо
модалок — текстовый confirm (`_confirm_with`, `tui/chat_repl.py:204-213`) и `permission.request`
в cycle-протоколе. Клавиатура — только Ctrl-C (прерывание хода) и Ctrl-D/EOF; keymap-редактора,
Vim-режима, тем и «питомцев» нет — и не нужно.

## 1.2 Функциональность

### Инструменты

| Инструмент | Где | Замечание |
|---|---|---|
| `shell` / `unified_exec` (exec_command, write_stdin) | `core/src/tools/handlers/shell_spec.rs`, `unified_exec.rs` | команда + workdir + tty + `yield_time_ms` + `max_output_tokens`; фоновые сессии |
| `apply_patch` | `core/src/tools/handlers/apply_patch_spec.rs`, грамматика `assets/tools/apply_patch.lark` | **FREEFORM**-инструмент: патч не в JSON, а по Lark-грамматике |
| MCP | `core/src/tools/handlers/mcp.rs`, `codex-mcp/`, `rmcp-client/` | stdio/HTTP, elicitation-одобрения |
| web search | `core/src/tools/handlers/` + `web_search` в конфиге (`config/src/config_toml.rs:496,726`) | режим задаётся конфигом |
| `view_image`, `current_time`, `get_context_remaining`, `new_context_window`, `sleep`, `wait_for_environment` | `core/src/tools/handlers/*_spec.rs` | **файловых `read_file`/`list_dir` в ядре нет**: чтение и правка идут через shell или MCP-filesystem |
| `plan`, `request_user_input`, `request_permissions` | `plan_spec.rs`, `request_user_input_spec.rs`, `request_permissions.rs` | планирование и вопросы человеку |
| `multi_agents` (spawn/send/wait) | `multi_agents*.rs`, крейт `agent-roles` | субагенты как инструменты |
| `tool_search` (deferred schemas) | `tools/src/tool_search.rs` | схемы инструментов по требованию |
| `code_mode` | крейты `code-mode*` | исполнение кода как инструмент |
| hooks, skills, plugins, apps | `core/src/hook_runtime/`, `skills/`, `plugin*`, `connectors/` | расширения |

### Approvals

`AskForApproval` — `protocol/src/protocol.rs:1165-1195`:

| Вариант | Смысл (из doc-комментариев) |
|---|---|
| `UnlessTrusted` (`untrusted`) | внутренняя политика для недоверенных проектов: команда требует одобрения, если явное правило execpolicy не разрешает её |
| `OnRequest` (default, alias `on-failure`) | модель сама решает, когда просить одобрение |
| `Granular(GranularApprovalConfig)` | по-категорийные выключатели: `sandbox_approval`, `rules`, `skill_approval`, `request_permissions`, `mcp_elicitations`; `false` — запрос автоматически отклоняется, а не показывается |
| `Never` | не спрашивать никогда; ошибки сразу возвращаются модели |

В задании слота перечислены режимы `untrusted`/`on-failure`/`on-request`/`trusted`. В клоне на
`55616cb` варианта `trusted` **нет**: `on-failure` — это alias `OnRequest`, а вместо `trusted`
появился `Granular` с по-категорийными выключателями. Это не ошибка задания, а дрейф API:
источник — `protocol/src/protocol.rs:1165-1195`.

Отдельно — **reviewer**: `approvals_reviewer="auto_review"` (guardian) маршрутизирует запросы
одобрения в автоматический ревьюер (`core/src/guardian/`, `core/src/tools/approvals.rs`).
Guardian — синхронный изолированный вызов ревьюера с собственным контекст-бюджетом
(`guardian/input_budget.rs`, `request_budget.rs`), таймаут `REVIEW_TIMEOUT = 90s`
(`ext/guardian-reviewer/src/lib.rs:95`). Важно: «Managed human checkpoints cannot be satisfied by
hooks, automated review, or reusable approvals» (`core/src/tools/approvals.rs:2`).
Одобрения кэшируются (`with_cached_approval`), в модалке есть вариант «не спрашивать для команд,
начинающихся с X».

### Sandbox

`SandboxPolicy` — `protocol/src/protocol.rs`:

| Политика | Поля |
|---|---|
| `danger-full-access` | без ограничений |
| `read-only` | `network_access: bool` |
| `external-sandbox` | `network_access: restricted/enabled` (процесс уже в чужой песочнице) |
| `workspace-write` | `writable_roots[]`, `network_access`, `exclude_tmpdir_env_var`, `exclude_slash_tmp` |

Реализации — `sandboxing/src/`: macOS Seatbelt (`seatbelt.rs` + политики
`seatbelt_base_policy.sbpl`, `seatbelt_network_policy.sbpl`, `seatbelt_read_only_platform_defaults.sbpl`),
Linux Landlock+seccomp (`linux.rs`, `linux_policy.rs`, `linux_pid_namespace.rs`), bubblewrap
(`bwrap.rs`), Windows restricted token (`windows.rs`), Windows MXC (`windows_mxc.rs`).
`SandboxType` — `protocol/src/sandbox.rs:19-25`: `None`, `MacosSeatbelt`, `LinuxSeccomp`,
`WindowsRestrictedToken`, `WindowsMxc`.

Внутри writable-root есть защищённые подпути: `WritableRoot { read_only_subpaths, protected_entries,
protected_metadata_names }` — чтобы `.git`, `.codex` и хуки нельзя было переписать из «разрешённой»
папки (`protocol/src/protocol.rs`, `WritableRoot::is_path_writable`).

### Execpolicy

`execpolicy-rules/src/decision.rs:9-19` — четыре решения: `Allow`, `Prompt` (ревьюер, при
`approval_policy="never"` отклоняется), `PromptUser` (свежее человеческое решение, независимо от
ревьюера), `Forbidden`. Правила — префиксные (`PrefixRule`), сетевые (`NetworkRule`), с
`codex execpolicy check` для проверки команды по политике.

### Память

`core/src/agents_md.rs:1-26`: `AGENTS.md` собирается по пути от корня проекта (маркеры
`project_root_markers`, по умолчанию `.git`) вниз до cwd, конкатенацией; `AGENTS.override.md` —
локальный override; `project_doc_fallback_filenames` — дополнительные имена; лимит
`project_doc_max_bytes` = 32 KiB (`config/src/config_toml.rs:76`); таймаут обнаружения 5 минут.
Плюс крейт `memories` и `/memories`.

### Субагенты и расширения

`/agents` — «agent command center», `/subagents` — переключение между субагентами сессии;
`multi_agents`-инструменты, роли в крейте `agent-roles`, меж-агентные сообщения
(`agent-message-board-*`). Расширения: `plugin`, `skills`, `hooks`, `apps`/`connectors`, `MCP`.

**У нас.** Инструментов 20 (`actions.py`), из них 13 — методы порта, 7 — обработчики цикла (`finish`, `jev_ask`, `ask_user`, `mcp_call`, `skill_view`, `stage_start`, `stage_finish`);
`shell` отсутствует по решению владельца T-32 (`КОНТРАКТ`, раздел 3). Approvals — два режима
(`ultra`, `careful`; легаси `smart`/`always`) плюс жёсткий пол `SAFETY`: секреты и разрушительные
действия подтверждаются в любом режиме (`safety.py:1-40`, `secret_reason()`). Sandbox у нас —
не профили ОС, а граница workspace + `secret_paths` + `network_gate` (SSRF/redirect/DNS-rebinding,
`network_gate.py`) + REPO-04 netns-доказательство (`scripts/run-repo04.sh`). Execpolicy-файлов нет:
есть `--trusted-command NAME=SHA256` и `--trusted-mcp-file` (`cli_parser.py:48-52`). Память —
опциональная SQLite с ревью (`memory.py`, `docs/harness/persistent-memory.md`), а не иерархия
Markdown-файлов; `AGENTS.md` мы **не** читаем (единственное упоминание — комментарий в
`desktop_workspace.py:177`).

## 1.3 Протокол действия

**Формат действия — не «один JSON».** Модель отвечает нативными function calls Responses API;
`apply_patch` — freeform-инструмент с грамматикой. Спецификации инструментов — `*_spec.rs` рядом
с обработчиками; `ToolSpec`/`ResponsesApiTool` — `tools/src/tool_spec.rs`, `tool_definition.rs`.

**Цикл хода.** `core/src/session/turn.rs`: запрос → поток событий (`SamplingStream`) → диспатч
инструментов через `ToolRouter` (`core/src/tools/router.rs`) → follow-up, пока модель не закончит.
Параллельные вызовы — `core/src/tools/parallel.rs`; повторные/вложенные — `orchestrator.rs`.
Лимита шагов в цикле нет: остановка — по завершении хода модели, по бюджету сессии
(`SessionBudgetExceeded`) или по прерыванию (`Op::Interrupt`).

**События.** `EventMsg` (`protocol/src/protocol.rs`) — внутренний event-поток; `Op` — команды
(Interrupt, CleanBackgroundTerminals, RealtimeConversation*, …). `app-server` — JSON-RPC 2.0
(`app-server-protocol/src/rpc.rs:1-2`), типизированный протокол v2
(`app-server-protocol/src/protocol/v2/`) с TS-экспортом (`ts_rs`).

**Компакция.** Локальная суммаризация (`core/src/compact.rs`), серверная компакция v2
(`compact_remote_v2.rs`), бюджет (`compact_token_budget.rs`), авто-компакция, ручная `/compact`,
`/recap` (пересказ текущего разговора), хуки `PreCompact`/`PostCompact`.

**MCP.** `codex-mcp`, `rmcp-client`; MCP-одобрения — отдельная категория в
`GranularApprovalConfig`; `mcp_policy.rs` в протоколе.

**Стрим.** SSE: `eventsource_stream::EventStreamError` в `core/src/client.rs:110`; обрывы
классифицируются (`stream closed before response.completed` — `session/turn.rs:3551-3556`).

**У нас.** Одно JSON-действие на ход (`{"action": ..., "params": {...}}`), ровно один объект,
плоский `finish` допустим (`loop.py:87-125`). Цикл — `loop.py` (1627 строк): лимиты → компакция →
бюджет до вызова → запрос → разбор → права роли → JEV → исполнение → запись шага → чекпоинт.
События — JSONL, codex-совместимые имена (`cli.py:21-22`: `thread.started`, `turn.started`,
`item.started/updated/completed`, `turn.completed`, `turn.failed`, `error`). Cycle-протокол для
desktop — свой JSONL с 30+ типами событий и terminal truth table (`cycle_protocol.py`).

## 1.4 Чекпоинты и сессии

**Rollout-файлы.** `rollout/src/recorder.rs:1` — «Persist Codex session rollouts (.jsonl) so sessions
can be replayed or inspected later». Политика сохраняемости — `rollout/src/policy.rs:14-30`: лимиты на
размер сохраняемых записей (`PERSISTED_MCP_ARGUMENTS_MAX_BYTES` 256 KiB,
`PERSISTED_MCP_RESULT_MAX_BYTES` 64 KiB, `PERSISTED_COMMAND_OUTPUT_MAX_BYTES` 64 KiB) и явные
маркеры усечения (`... command output truncated for persistence ...`). Старые rollout-файлы
сжимаются zstd (`rollout/src/compression.rs:26` — суффикс `.zst`).

**Resume/fork.** `codex resume` (пикер или `--last`), `codex fork`, `/resume`, `/fork`,
`codex archive/delete/unarchive`; состояние — thread store/state DB; `/rollout` печатает путь файла.

**Undo.** Разговорного undo нет (см. 1.1). Append-only rollout + fork — единственный способ
«откатиться». `/undo` в TUI — undo правки в композере.

**У нас.** `checkpoint.json` каждые 10 шагов и при любой остановке, атомарная запись
(`config.py:63`, `session.py:60,97`); чекпоинт хранит счётчики и серию «почти-нет», чтобы resume не
обнулял лимиты (`КОНТРАКТ`, раздел 12). `session.jsonl` — по записи на шаг, `jev.log` — журнал и
агрегаты JEV, `artifacts/` — большие выводы и скриншоты с TTL 7 дней. `handoff.jsonl`/`handoff.json` —
терминальные квитанции, включая смерть процесса (`handoff.py:9-11,35-36`). `/undo` у нас есть и
откатывает **файлы** по write-journal с проверкой получателя (`rewind.py`, `patch.py`).

## 1.5 Headless-вывод

`codex exec` — `exec/src/cli.rs`:

| Флаг | Что делает |
|---|---|
| `--json` (alias `--experimental-json`) | JSONL-события в stdout |
| `-o/--output-last-message FILE` | последнее сообщение агента в файл |
| `--output-schema FILE` | JSON Schema финального ответа (не с `review`) |
| `--ephemeral` | не писать файлы сессии |
| `--skip-git-repo-check` | работать вне git-репозитория |
| `--ignore-user-config`, `--ignore-rules`, `--strict-config` | управление конфигом/правилами |
| `--remote ADDR`, `--remote-auth-token-env` | подключиться к живому app-server |
| `--color`, `--cd/-C`, `--add-dir`, `--worktree` | окружение |

События JSONL — `exec/src/exec_events.rs:10-45`: `thread.started{thread_id}`, `turn.started`,
`turn.completed{usage}`, `turn.failed{error}`, `item.started/updated/completed{item}`,
`error{message}`. `Usage` — `input_tokens`, `cached_input_tokens`, `cache_write_input_tokens`,
`output_tokens`, `reasoning_output_tokens`. Типы item — `ThreadItemDetails`: `agent_message`,
`reasoning`, `command_execution`, `file_change`, `mcp_tool_call`, `tool_call`,
`function_call_output`, `hook_prompt`.

**Коды выхода:** `0` — успех, `1` — любая ошибка (`exec/src/lib.rs:1827-1829`:
`if error_seen || event_processor.output().truncated() { exit(1) }`). Других кодов в `exec` нет.

**У нас.** `run --json` — JSONL с теми же именами событий и полями usage (`cli.py:563-604,647`);
`-o/--output-last-message` уже есть (`cli_parser.py:73`); коды ядра — `0` успех, `1`
неполный/остановленный, `2` аргументы/конфиг/неизвестная сессия, `4` ошибка файла отчёта, `130`
прерывание (`README.md:87-90`), плюс расширенная таблица для owner-команд
(`exit_codes.py:1-17`: 0/1/2/3/4/5/6/130). `handoff <session> --json` даёт терминальную квитанцию
без вызова модели. В корпусе `result.json` каждого кейса — это ровно захваченный вывод
`run --json` (`checks/run_corpus.sh:170,205`), который читает `checks/corpus.py:660-667`:
JSONL-протокол и есть машинно читаемый артефакт, отдельного «result-объекта» не требуется.

## 1.6 Обработка ошибок

**Типы.** `protocol/src/error.rs`: `CodexErr { details: CodexErrorDetails, subreason, retry_after,
agent_context }`; `CodexErrKind` — сериализуемая дискриминанта; `RetryPolicy { Never,
ServerDirected, Backoff, FallBackToHttp }`.

**Неполный ответ — терминальная ошибка, а не «успех».** `ResponseIncompleteError { partial_output,
reason, response_id, token_usage }` (`protocol/src/error.rs:127-137`), текст
`Incomplete response returned, reason: {reason}`. `is_terminal_sampling_outcome()`
(`core/src/responses_retry.rs:71-86`) относит к терминальным `ResponseIncomplete`,
`UsageAccountingFailed`, `SessionBudgetExceeded`, `APISpendLimitExceeded`,
`GatewaySpendLimitExceeded`, `InferenceHookDenied` — «a new generation cannot repair a terminal
provider response». Частичный вывод сохраняется только как trace-доказательство, в диспатч
инструментов не попадает (`core/src/client.rs:3467-3494`).

**Ретраи.** `core/src/responses_retry.rs:32-35`: `INITIAL_CONNECTION_RETRY_DELAY = 5s`,
`MAX_CONNECTION_RETRY_DELAY = 60s`, `LONG_RETRY_WAIT = 10s`,
`MAX_POST_TURN_REMOTE_COMPACTION_RETRIES = 2`. Серверный `Retry-After` уважается; при исчерпании
лимита 429 сообщение содержит время повтора в UTC (`Try again at ...`, строки 44-68).
Content-filter получает отдельную подсказку перед решением о ретрае.

**Обрыв стрима.** `Stream("stream closed before response.completed")` (`session/turn.rs:3551-3556`);
при прерывании с очередью сообщений (`draining_for_mailbox`) ход не ретраится без нового ввода.

**Телеметрия.** `analytics/`, `otel/`, `statsig/`, `record_responses`, `see_event_completed_failed`.

**Связь с нашим гейтом K2.** Codex не считает пустой/неполный ответ «нормальным ходом»: это
отдельная терминальная ошибка с причиной и `response_id`. Но и не ретраит её — ретраи только
транспортные. Наш K2-класс (`пустой контент при finish_reason=stop`) у Codex попадает в
`ResponseIncomplete`/`Stream`, то есть в журнал ошибок, а не в «успешный шаг».

**У нас.** `MAX_PROTOCOL_ERRORS = 5` подряд (`loop.py:70`), коды `empty_final`, `invalid_json`,
`duplicate_field`, `invalid_constant`, `unknown_action`, `invalid_schema`
(`loop.py:87-125`, `actions.py:12-25`); после каждого отказа — короткая коррекция агенту
(`protocol_correction`, `loop.py:205-236`), шаг засчитывается. Семантические ошибки протокола не
ретраятся — как и у Codex. Транспорт: один повтор в окне `--wait-window` (по умолчанию 15 с) с
учётом `Retry-After`, затем одна попытка резервного маршрута (`model.py:55-75,129-136`;
`README.md:106-110`).

---

# 2. Google Gemini CLI

## 2.1 Интерфейс

**Поверхности.** Ink/React TUI (`packages/cli/src/ui`), headless `gemini -p`, ACP-режим
(`docs/cli/acp-mode.md`, `packages/cli/src/acp`), `a2a-server`, IDE-companion и VS Code-расширение
(`packages/vscode-ide-companion`), sandbox-контейнер с пробросом IDE-моста.

**Экраны и состояния.** Главный чат с историей, футер со счётчиком загруженных контекстных файлов
(`docs/cli/gemini-md.md`), диалог подтверждения инструмента (diff или точная команда,
`docs/reference/tools.md`), диалог Plan Mode («Yes, automatically accept edits» / «Yes, manually
accept edits», `docs/cli/plan-mode.md`), Session Browser с поиском по `/`, Rewind-пикер
(Up/Down, preview числа изменённых файлов, затем выбор: разговор+код / только разговор / только
код / отмена), диалог sandbox expansion, `/tools`, `/mcp`, `/memory show`, `/agents`, `/stats`,
`/theme`, `/settings`.

**Клавиатура** (`docs/reference/keyboard-shortcuts.md` → `shots/gemini-keyboard-shortcuts.md`):
`Shift+Tab` циклически переключает режимы одобрения (Default → Auto-Edit → Plan), `Esc Esc` —
rewind, `Ctrl+L` — визуальная очистка (контекст сохраняется), `Ctrl+X` — открыть план во внешнем
редакторе, `@` — файл, `!` — shell-команда пользователя.

**Слэш-команды** (`docs/reference/commands.md`): `/about`, `/agents` (list/reload/enable/disable/
config), `/auth`, `/bug`, `/chat` (= `/resume`, с подкомандами checkpoints), `/clear`, `/commands`,
`/compress`, `/copy`, `/directory`, `/docs`, `/editor`, `/extensions`, `/help`, `/hooks`, `/ide`,
`/init`, `/mcp`, `/memory`, `/model`, `/permissions`, `/plan`, `/policies`, `/privacy`, `/quit`, `/restore`,
`/resume`, `/rewind`, `/settings`, `/shells`, `/skills`, `/stats`, `/terminal-setup`, `/theme`,
`/tools`, `/upgrade`, `/vim`, `/setup-github`.

**Headless-видимость.** `-p/--prompt`, `--output-format text|json|stream-json`; в non-TTY
headless включается автоматически (`docs/cli/headless.md`).

**У нас.** См. 1.1: две поверхности, 15 слэш-команд (+`/quit`=`/exit`), текстовый confirm. Из gemini-подобного у нас
есть `/resume`, `/status`, `/diff`, `/undo`, `/branch`, `/model`, `/mode`, `/agents`, `/steer`,
`/skills`, `/dict`, `/preset`, `/sync` (`shots/ours-chat-slash-help.txt`). Чего нет: `/rewind`
(разговор), `/restore`, Session Browser с поиском, Plan Mode как отдельного read-only режима
(у нас стадии и `plan_before_edit`), `/compress` (у нас автоматическая компакция).

## 2.2 Функциональность

### Инструменты (`docs/reference/tools.md`)

`run_shell_command` (интерактивные сессии, фоновые процессы), `glob`, `grep_search`,
`list_directory`, `read_file` (текст/картинки/аудио/PDF), `read_many_files`, `replace`,
`write_file`, `ask_user`, `write_todos`, `tracker_*` (экспериментальные), `list_mcp_resources`,
`read_mcp_resource`, `activate_skill`, `get_internal_docs`, `enter_plan_mode`, `exit_plan_mode`,
`complete_task` (только субагентам), `google_web_search`, `web_fetch` (с валидацией против
private/reserved IP; в Plan Mode требует подтверждения).

### Approvals

`packages/core/src/policy/types.ts:49-66`:

```ts
export enum ApprovalMode {
  DEFAULT = 'default',
  AUTO_EDIT = 'autoEdit',
  YOLO = 'yolo',
  PLAN = 'plan',
}
export const MODES_BY_PERMISSIVENESS = [PLAN, DEFAULT, AUTO_EDIT, YOLO];
```

`--approval-mode default|auto_edit|yolo|plan` (`docs/reference/configuration.md:2901-2913`);
`auto_edit` автоматически одобряет правки (`replace`, `write_file`), остальное спрашивает;
`yolo` — всё; `plan` — read-only (экспериментальный).

### Policy engine

`docs/reference/policy-engine.md` (+ `shots/gemini-policy-engine.md`): TOML-правила в
`~/.gemini/policies/*.toml`, условия `toolName` (с wildcard `*`, `mcp_server_*`, `mcp_*`),
`argsPattern` (RE2 по стабильному JSON, разделитель `\x00`), `interactive`; решения
`allow|deny|ask_user`; приоритеты: tier base Default 1 / Extension 2 / Workspace 3 (сейчас
**не работает**, issue #18186) / User 4 / Admin 5, внутри тира `toml_priority/1000`.
Важное: глобальный `deny` **полностью исключает инструмент из памяти модели**; `ask_user` в
non-interactive трактуется как `deny`. Ограничения RE2: нет lookaround/backref, потолок
повторов 1000, скомпилированный размер ≤ 2000 инструкций.

### Sandbox

`docs/cli/sandbox.md` (+ `shots/gemini-sandbox.md`):

| Способ | Особенности |
|---|---|
| macOS Seatbelt | профили `permissive-open/proxied`, `restrictive-open/proxied`, `strict-open/proxied` |
| Docker/Podman | образ `ghcr.io/google/gemini-cli`, workspace монтируется по тому же абсолютному пути |
| Windows native | `icacls` Low Mandatory Level; изменения integrity **persist** после сессии |
| gVisor/runsc | `docker run --runtime=runsc`, сильнейшая изоляция |
| LXC/LXD | экспериментально, контейнер должен уже работать |
| tool-level | `security.toolSandboxing`, bwrap на Linux |

`packages/core/src/sandbox/linux/bwrapArgsBuilder.ts:38-46`: `--unshare-all`, `--new-session`,
`--die-with-parent`, `--share-net` только при разрешённой сети; `/` — read-only bind, свежие
`/dev`, `/proc`, `/tmp`. Маскирование секретов —
`packages/core/src/services/sandboxManager.ts:198-211`: `GOVERNANCE_FILES` (`.gitignore`,
`.geminiignore`, `.git`) и `SECRET_FILES` (`.env`, `.env.*`) скрываются в песочнице
(`findSecretFiles`, глубина 1 по умолчанию). Есть sandbox expansion: при отказе — запрос
дополнительных прав на один запуск; `SANDBOX_MOUNTS`, `SANDBOX_FLAGS`, UID/GID-маппинг.

### Память

`docs/cli/gemini-md.md`: три уровня — глобальный `~/.gemini/GEMINI.md`, workspace + родительские
каталоги, JIT-файлы при доступе инструмента к каталогу (до trusted root). Импорты `@file.md`
(`docs/reference/memport.md`), `context.fileName` (можно `["AGENTS.md","CONTEXT.md","GEMINI.md"]`),
`/memory show|reload`. Memory-tool пишет факты в Markdown-файлы; Auto Memory
(`docs/cli/auto-memory.md`) — экспериментальный, off by default, сканирует прошлые сессии и
кладёт **предложения** (patch-файлы и `SKILL.md`) в inbox, применяет только после ревью.

### Субагенты и расширения

`docs/core/subagents.md`: `codebase_investigator`, `cli_help`, `generalist`; каталоги
`~/.gemini/agents`, `.gemini/agents`; `@name` форсирует субагента; `DEFAULT_MAX_TURNS = 30`
(`packages/core/src/agents/types.ts:51`), переопределяется в `agents.overrides`.
Расширения — `docs/extensions/`, hooks — `docs/hooks/`, skills — `docs/cli/skills.md` и
инструмент `activate_skill`.

**У нас.** Инструменты — 20 действий, `shell` нет. Approvals — `ultra`/`careful` + жёсткий пол
SAFETY + JEV; policy-файлов нет. Sandbox — граница workspace, `secret_paths`, `network_gate`,
netns-доказательство; контейнеров и Seatbelt-профилей нет (и не нужно: у нас нет shell-действия,
а MCP-процессы запускаются с минимальным env и cwd `/`, `mcp_stdio.py:296-315`). Память —
SQLite + ревью + `facts.json` с проверкой цитат (`project_memory.py`), Auto-Memory-инбокса нет.
Субагенты — роли из реестра, `spawn`/`wait_children`, пересечение прав ребёнка с родителем,
`max_depth=3` (`children.py`, `КОНТРАКТ` раздел 5).

## 2.3 Протокол действия

**Формат.** Нативные function calls Gemini API (`functionCall` parts). Планировщик —
`packages/core/src/scheduler/` (`scheduler.ts`, `state-manager.ts`): очередь вызовов, проверка
политик, подтверждения, исполнение, результаты.

**Цикл.** `packages/core/src/core/client.ts:86` — `MAX_TURNS = 100`; `sendMessageStream` крутит
ходы, пока модель не завершит или не упрётся в лимит (`FatalTurnLimitedError`, код 53).

**Компакция.** `/compress` заменяет весь контекст разговора суммарией; авто-компрессия в
`packages/core/src/context/`; rewind работает сквозь точки компрессии.

**Хуки.** BeforeTool/AfterTool/BeforeModel/AfterModel/BeforeAgent/AfterAgent
(`docs/hooks/`), MCP prompts как слэш-команды, custom commands из `.toml`.

**Стрим.** `StreamEventType`: `CHUNK`, `RETRY`, `AGENT_EXECUTION_STOPPED`,
`AGENT_EXECUTION_BLOCKED` (`geminiChat.ts:96-104`).

**У нас.** Один JSON-action, 20 действий, `MAX_PROTOCOL_ERRORS=5`, свои события JSONL и cycle
protocol. Компакция — по переполнению, keep-5, маркер `[Old tool result content cleared]`
(`compaction.py:1-84`), а не по «/compress».

## 2.4 Чекпоинты и сессии

**Автосохранение сессий.** `~/.gemini/tmp/<project_hash>/chats/` — полная история, включая
инструменты (входы/выходы) и статистику токенов (`docs/cli/session-management.md`).
`--resume` (последняя / по индексу / по UUID), `/resume` — Session Browser с поиском, ручные
тегированные чекпоинты `/resume save|list|resume|delete|share`, алиас `/chat`. Параллельные
сессии — git worktrees (`docs/cli/git-worktrees.md`).

**Checkpointing файлов.** `docs/cli/checkpointing.md`: перед правкой — снапшот в **теневом git**
`~/.gemini/history/<project_hash>` (не трогает git проекта), история разговора и сам tool call —
в JSON в `~/.gemini/tmp/<project_hash>/checkpoints`; `/restore [file]` возвращает файлы,
разговор и **пере-предлагает** исходный tool call. По умолчанию выключено
(`general.checkpointing.enabled`), флаг `--checkpointing` удалён в 0.11.0.

**Rewind.** `docs/cli/rewind.md`: `Esc Esc` или `/rewind`, выбор взаимодействия, затем
«разговор+код» / «только разговор» / «только код». Не откатывает ручные правки и изменения
через `!` shell. Работает сквозь компрессию.

**У нас.** `checkpoint.json` каждые 10 шагов + при остановке, атомарно; resume продолжает ту же
задачу, шаги после чекпоинта не считаются «уже сделанными» (`КОНТРАКТ` раздел 1). Файловый
`/undo` — по write-journal с receipt и blob-проверкой (`rewind.py`, `write_journal.py`), а не
снапшотом всего проекта. Разговорного rewind нет.

## 2.5 Headless-вывод

`gemini -p` + `--output-format` (`packages/cli/src/config/config.ts:481`):

| Формат | Что выдаёт |
|---|---|
| `text` | финальный текст |
| `json` | один объект `{session_id, response, stats, error?, warnings?}` (`packages/core/src/output/json-formatter.ts:14-46`) |
| `stream-json` | JSONL: `init`, `message`, `tool_use`, `tool_result`, `error`, `result` (`packages/core/src/output/types.ts:30-37`) |

`result` несёт `status` и `stats` с разбивкой по моделям (`convertToStreamStats`).

**Коды выхода** (`packages/core/src/utils/exitCodes.ts:7-13` + `packages/core/src/utils/errors.ts:81-126`):

| Код | Класс |
|---|---|
| 0 | успех |
| 41 | ошибка аутентификации |
| 42 | ошибка ввода/аргументов |
| 44 | ошибка песочницы |
| 52 | ошибка конфигурации |
| 53 | исчерпан лимит витков |
| 54 | ошибка исполнения инструмента |
| 55 | недоверенный workspace |
| 130 | отмена (SIGINT) |

`docs/cli/headless.md` документирует только 0/1/42/53 — фактических кодов больше.

**У нас.** `run --json` (JSONL) + `-o` + `handoff --json`; коды 0/1/2/4/130 для ядра и
0/1/2/3/4/5/6/130 для owner-команд. Одиночного JSON-объекта «как у gemini» нет.

## 2.6 Обработка ошибок

**Ретраи транспорта.** `packages/core/src/utils/retry.ts:22-52`:
`DEFAULT_MAX_ATTEMPTS = 10`, `initialDelayMs = 5000`, `maxDelayMs = 30000`, экспонента с jitter;
ретраятся 429, 499, 5xx и перечень сетевых кодов (`ECONNRESET`, `ETIMEDOUT`, `EPIPE`,
`ERR_STREAM_PREMATURE_CLOSE`, …); **не** ретраятся `ENETUNREACH`, `EHOSTUNREACH`, `EACCES`,
`EPERM`, TLS-ошибки и 400.

**Ретраи посреди стрима.** `MID_STREAM_RETRY_OPTIONS { maxAttempts: 4, initialDelayMs: 1000,
useExponentialBackoff: true }` (`geminiChat.ts:110-118`).

**Пустой ответ — отдельный класс ошибки.** `InvalidStreamError` (`geminiChat.ts:385-407`) с типами
`NO_FINISH_REASON`, `NO_RESPONSE_TEXT`, `MALFORMED_FUNCTION_CALL`, `UNEXPECTED_TOOL_CALL`,
`MAX_TOKENS_EXCEEDED`, `SAFETY_BLOCKED`, `RECITATION_BLOCKED`, `OTHER_BLOCKED`,
`THINKING_ONLY_RESPONSE`. Перед решением «пусто» текст нормализуется: убираются zero-width
символы (`\u200B-\u200D\uFEFF\u200E\u200F`) и HTML-комментарии, затем `trim()`
(`geminiChat.ts:1799-1814`). Пустой текст при обычном `STOP` — это `NO_RESPONSE_TEXT`
(ошибка), а не успешный ход.

**Контекстный nudge.** `applyRetryNudge` (`geminiChat.ts:316-380`) добавляет system-строку в
**конец** contents (не в systemInstruction), чтобы не сбить prefix cache:
`THINKING_ONLY_NUDGE_MESSAGE` и `NO_RESPONSE_TEXT_NUDGE_MESSAGE`. Nudge применяется только на
ретрае после соответствующего `InvalidStreamError` (`geminiChat.ts:1170-1190`).

**Пользовательские сообщения.** `packages/core/src/utils/constants.ts:20-40`:
`TRUE_EMPTY_RESPONSE_MESSAGE`, `EMPTY_RESPONSE_COMPRESS_SUGGESTION`,
`THINKING_ONLY_COMPRESS_SUGGESTION`, `MAX_TOKENS_EXCEEDED_SUGGESTION`, `SAFETY_BLOCKED_MESSAGE`,
`RECITATION_BLOCKED_MESSAGE`, `OTHER_BLOCKED_MESSAGE`. В headless `NO_RESPONSE_TEXT` даёт
`error`-событие с `TRUE_EMPTY_RESPONSE_MESSAGE` (`nonInteractiveCli.ts:510-545`) и
`recordSemanticValidationError` в телеметрию.

**Связь с K2.** Это самый близкий к нашему гейту механизм: у Gemini пустой ответ при
`finish_reason=stop` — явная семантическая ошибка с типом, тремя ретраями и nudge; после
исчерпания — внятное сообщение, а не «тихий успех».

**У нас.** `empty_final` — ошибка протокола, счётчик +1, коррекция агенту, шаг засчитан; после 5
подряд — остановка `protocol_errors` (`loop.py:1017-1035`). Ретрая семантических ошибок нет;
транспорт — один повтор в окне ожидания + один резервный маршрут.

---

# 3. Аудит лишнего

Что Sqwidix тащит, а Codex и Gemini CLI обходятся без этого. Цифры — `wc -l` по
`harness/src/harness` (всего 40 698 строк Python).

## 3.1 Модули без аналога у обоих

| Модуль | Строк | Аналог у Codex | Аналог у Gemini | Вердикт |
|---|---:|---|---|---|
| `sync_transport.py` | 2036 | нет (cloud tasks — другое) | нет | **ядро продукта**: staging/upload/download/apply/rollback; не резать, но это самая большая не-агентская часть |
| `sidecar.py` | 1647 | app-server (JSON-RPC) | ACP | наш sidecar — односторонний JSONL для desktop; держать, но не развивать в JSON-RPC без нужды |
| `cycle.py` + `cycle_protocol.py` | 1241 | app-server v2 | ACP | контракт desktop; нужен, пока есть desktop |
| `distributed/` (15 файлов) | 3402 | нет | нет | планировщик по узлам (leases, admission, placer, worktree). Ни один конкурент не тянет распределённость в CLI — это наша отдельная ставка |
| `self_install.py` + worker | 613 | `codex update` | npm | SSH-установка с квитанцией и откатом; уникально |
| `review.py`/`reviewer.py`/`review_cli.py`/`self_review.py` | 955 | `codex review` (один ревьюер) | нет | наш «review ladder» (разработчик + два клиента + интеграция) шире; `codex review` — одна команда |
| `arbiter.py` | 91 | guardian (90 с, отдельная сессия) | нет | наш арбитр дешевле (read-only, порог 2), но и слабее семантически |
| `intake.py` + `project_intake.py` | 607 | нет | нет | интервью перед задачей; уникально |
| `skills_marketplace.py`/`skills_kb.py`/`skills_progressive.py` | 1029 | plugins+skills | extensions+skills | паритет по смыслу, у нас ещё облачный маркетплейс |
| `code_search.py` | 483 | `tool_search` (схемы инструментов) | `grep_search`/`glob` | AST+BM25 по коду — сильнее их поиска по файлам |
| `desktop_*.py` | 842 | Desktop app | IDE companion | паритет по смыслу |
| `patch.py`/`rollback.py`/`rewind.py`/`write_journal.py` | — | нет | shadow git | наш откат точнее (per-file receipts) |
| `workspace_manifest.py`, `check_catalog.py`, `check_presets.py` | — | нет | нет | наши проверки/манифест |
| `progress_heartbeat.py` | — | нет (стрим сам показывает) | `update_topic` | у нас таймерный heartbeat в журнал/чат |

Вывод: «лишнего» в смысле «ненужного» мало — почти всё либо ядро продукта (sync/desktop/
distributed), либо наши сознательные ставки (review ladder, arbiter, intake). Реальные
кандидаты на заморозку — не модули, а **поверхности**: 23 top-level команды и 15 слэш-команд (+`/quit`=`/exit`)
против 30 CLI-команд Codex и ~40 слэш-команд Gemini — мы уже компактнее, расти дальше некуда.

## 3.2 Состав команд

| | Sqwidix | Codex | Gemini |
|---|---|---|---|
| Top-level CLI | 23 (`shots/ours---help.txt`) | ~30 (`cli/src/main.rs:142-227`) | флаги + подкоманды `mcp`, `extensions`, `skills`, `hooks`, `gemma`, `models` (`packages/cli/src/config/config.ts:284-289`) |
| Слэш-команды | 15 (`shots/ours-chat-slash-help.txt`) | ~65 (`tui/src/slash_command.rs:12-92`) | ~40 (`docs/reference/commands.md`) |
| Режимы одобрения | 2 (+2 легаси) + пол SAFETY | 4 (`untrusted`/`on-request`/`granular`/`never`) + reviewer | 4 (`default`/`autoEdit`/`yolo`/`plan`) |
| Политики правилами | нет (sha256-доверие команд/MCP) | execpolicy (4 решения, префиксы, сеть) | policy engine (TOML, приоритеты, RE2) |
| Sandbox | workspace + secret_paths + netns + network gate | 4 политики, Seatbelt/Landlock/seccomp/bwrap/Windows | 6 способов + tool-level bwrap |
| Память | opt-in SQLite + facts.json | AGENTS.md иерархия + memories | GEMINI.md иерархия + auto-memory inbox |
| Разговорный undo | нет (файловый `/undo`) | нет | `/rewind` (разговор+код) |
| JSONL headless | да (codex-совместимые имена) | да | да (`stream-json`) |
| Одиночный JSON-результат | нет | нет | да (`json`) |

## 3.3 JEV/arbiter против их approvals

| | Наш JEV | Codex guardian | Gemini policy engine |
|---|---|---|---|
| Что решает | «опасно ли действие для цели» | «одобрить ли конкретный запрос» | «allow/deny/ask по правилу» |
| Механизм | дешёвый классификатор по loopback, 8 с | полноценный ревьюер, отдельная сессия, 90 с | детерминированные TOML-правила, RE2 |
| Контекст | цель + действие + 3 шага, ≤3000 символов | транскрипт с бюджетом (`input_budget.rs`) | аргументы инструмента как стабильный JSON |
| Стоимость | копейки, не шаг агента | дорого (вызов модели), но точнее | ноль (детерминизм) |
| Поведение при сбое | опасное — блок, обычное — пропуск | `None` → обычный пользовательский флоу | правило не компилируется → пропуск правила с ошибкой при старте |
| Настройка | пороги 0.6/0.4 зашиты | `AskForApproval` + `approvals_reviewer` | tier + priority 0..999 |
| Покрытие | все действия, включая браузер и запись вне папки | shell/patch/MCP/network/request_permissions | по имени инструмента и аргументам |

Мы выигрываем в дешевизне и в том, что JEV видит **цель задачи**; проигрываем в семантике
(классификатор не понимает сложных сценариев) и в детерминизме (нет правил «этот путь всегда
нельзя»). Отсюда предложения S132-05…S132-07.

Отдельно про имя: наш `execution_policy.py` — **не** политика исполнения агента, а валидатор
desktop-настроек и каталога моделей (`bounded_int`, `exact_object`, `MAX_SETTINGS_BYTES = 64 KiB`,
`policy()`/`models()`), к approvals он отношения не имеет. Настоящая политика исполнения —
`safety.py` (режимы + SAFETY-пол) и `jev.py` (решение о риске). У Codex «policy» — это
`AskForApproval`+execpolicy, у Gemini — policy engine; при чтении наших документов имя
`execution_policy.py` может ввести в заблуждение, и это стоит поправить в 0.1.4.0 (переименовать
или задокументировать в шапке модуля).

## 3.4 Что не тащить

- **Seatbelt/Landlock/Windows-профили** (Codex): у нас нет shell-действия; для MCP хватает
  минимального env и cwd `/`. Держать netns-доказательство REPO-04 и `network_gate`.
- **Docker/Podman/gVisor/LXC** (Gemini): требует демона и образа; наш профиль — «работать без
  инфраструктуры».
- **65 слэш-команд и keymap-редактор** (Codex): поверхность без продукта.
- **AGENTS.md-бюджет в байтах** (Codex `project_doc_max_bytes` 32 KiB): прямое нарушение A20.
- **Auto-memory сканирование прошлых сессий** (Gemini): у нас уже есть ревью-интервал и
  `facts.json`; фоновое сканирование — новый процесс и новая приватность.
- **JSON-RPC app-server** (Codex): у нас sidecar JSONL; двусторонний RPC — отдельный продукт.

---

# 4. У нас лучше

Каждый пункт — с доказательством из нашего кода/документов.

1. **Коды выхода.** Codex `exec` умеет только 0/1 (`exec/src/lib.rs:1827-1829`); Gemini путает
   документированные и фактические коды (`docs/cli/headless.md` — 0/1/42/53, а в коде ещё
   41/44/52/54/55/130). У нас таблица `exit_codes.py:1-17` (0/1/2/3/4/5/6/130) и отдельно
   задокументированные коды ядра (`README.md:87-90`), включая `4` для ошибки файла отчёта и
   `130` для прерывания.
2. **Терминальная квитанция после смерти процесса.** `handoff.jsonl`/`handoff.json` +
   `died/unknown`, проверка блокировки при первом чтении (`handoff.py:9-11,35-36`;
   `README.md:138-144`). У Codex есть rollout и resume, у Gemini — session JSON и `--resume`,
   но отдельной квитанции «процесс умер, исход неизвестен» с кодом `died/unknown` нет ни у кого
   из них: после падения статус восстанавливается только новым запуском.
3. **Точный файловый откат.** `rewind.py` + `write_journal.py`: receipt на запись, blob с
   проверкой содержимого, отказ при несовпадении identity. Gemini откатывает весь проект
   теневым git-снапшотом (`docs/cli/checkpointing.md`), Codex не откатывает вовсе. Наш откат
   не требует git и не затирает чужие правки.
4. **Секреты.** `secret_paths.json` + `secret_paths.py`: 9 компонентов, 5 префиксов, 6 суффиксов,
   точные имена, allowlist для `.env.example`/`public.pem`, NFKC-нормализация и отказ NTFS ADS.
   Gemini маскирует только `.env`/`.env.*` и `.git` в песочнице
   (`sandboxManager.ts:198-211`); Codex защищает `.git`/`.codex` внутри writable-root и имеет
   redaction-санитайзер из четырёх regex (`secrets/src/sanitizer.rs:10-20`), но политики
   путей-секретов у него нет. Плюс MCP-процессы у нас запускаются с `env={"PATH","LANG"}`,
   `cwd="/"` и без пользовательского env (`mcp_stdio.py:296-315`), а конфиг с непустым `env`
   отвергается.
5. **Сетевые разрешения с областями и TTL.** SSRF-защита есть у обоих: у Codex прокси
   отвергает non-public IP, включая NAT64-вариант `64:ff9b::169.254.169.254`
   (`network-proxy/src/policy.rs:390-419`), у Gemini `web_fetch` валидирует адреса
   (`docs/reference/tools.md`). Наше отличие — области `allow_once|allow_session|allow_project`
   и **TTL проектного разрешения 7 дней** (`network_gate.py:17-20`); у Codex сетевое правило
   (`NetworkRule`) бессрочно, у Gemini сеть — бинарный `--share-net`/профиль песочницы.
6. **Проверка правды про изоляцию.** REPO-04 сравнивает inode netns раннера и сценария и требует
   `ENETUNREACH` (`scripts/run-repo04.sh:1-20`); при недоступности `unshare` фиксирует точную
   причину и условие повторной проверки, а не выдаёт «изоляция есть». Аналога такой
   рантайм-проверки (inode + `ENETUNREACH`) в обоих клонах не найдено: у них sandbox
   считается работающим по факту флага/профиля.
7. **Бюджет до вызова и fail-closed на некорректном лимите.** И Codex (`core/src/model_request.rs:14-26`,
   `check_budget` перед отправкой), и мы (`limits.decide`) проверяем бюджет **до** запроса. Наше
   отличие — `invalid_limit`: `nan`/`inf`/`bool`/нечисло не отключают бюджет молча, а дают отказ
   (`limits.py:23-46`, `КОНТРАКТ` раздел 8). У Codex бюджет приходит из rollout/session-аккаунтинга,
   и отдельной проверки «лимит нельзя проверить» нет.
8. **Цель задачи — отдельным полем решения.** `build_request()` кладёт цель, причину проверки,
   действие и последние 3 шага (`jev.py:96-110`), с усечением и вырезанием секретов. Policy
   engine Gemini цель не видит вовсе (только `toolName`+`argsPattern`); guardian Codex видит
   транскрипт, включая корневые сообщения (`core/src/guardian/prompt.rs:211`), но отдельного
   поля «цель» и явного правила её усечения у него нет.
9. **Агрегаты решений.** `jev.log` с агрегатами (да/нет/блоки/почти-нет/замены после блока)
   и итоговой строкой `kind=summary` (`jev.py:114-140`), плюс `session.jsonl` с кодом
   протокольной ошибки и `finish_reason` (`loop.py:1026-1028`). У Codex и Gemini решения видны
   в общем транскрипте/rollout, но агрегатов «сколько раз классификатор ошибся» нет.
10. **Один источник правды действий.** `actions.py` — таблица 20 действий, из неё читают цикл,
    порт и parity-тест (`КОНТРАКТ` раздел 11). У Codex спецификации размазаны по `*_spec.rs`,
    у Gemini — по классам инструментов; аналог нашего parity-теста «каждый пункт таблицы
    отображён на метод порта» в обоих клонах не найден.
11. **Отчёт о поломке.** `breakage_report.py` с тремя обязательными частями, идемпотентностью,
    retry и `delivered=False` в журнале (`README.md:146-161`). У конкурентов — логи и телеметрия,
    отдельного отчёта с причиной/деталью/действием и статусом доставки нет.
12. **Компакция без потери ссылки.** `compaction.py`: стабильный system-префикс, keep-5,
    маркер `[Old tool result content cleared]` и ссылка на полный транскрипт
    (`КОНТРАКТ` раздел 6). Gemini `/compress` заменяет контекст суммарией целиком; Codex
    компакция сложнее, но у нас правило «первая строка со ссылками остаётся» зафиксировано
    контрактом.
13. **Обрыв стрима не доходит до парсера.** `_read_sse` принимает поток только при наличии `finish_reason`, иначе поднимает `ModelUnavailable(kind="stream_truncated")`, а частичный текст **сознательно** отбрасывает — половина JSON не может случайно оказаться валидным (`model.py:251-300`). Codex делает то же через `ResponseIncomplete`/`Stream`; у нас это записано в docstring модели, то есть является контрактом, а не побочным эффектом.

---

# Приложение: что снято и где лежит

- `shots/ours-*.txt|json` — машинные capture наших экранов (рецепт в задании слота).
- `shots/codex-*.snap` — официальные TUI-снапшоты Codex (текст интерфейса, сгенерирован тестами).
- `shots/codex-docs-exec-stub.md` — доказательство, что docs Codex в репозитории — заглушка.
- `shots/gemini-*.md` — официальные документы Gemini CLI (headless, checkpointing, sandbox,
  policy engine, plan mode, rewind, keyboard shortcuts).
- Источник каждого файла — `shots/README.md`.
