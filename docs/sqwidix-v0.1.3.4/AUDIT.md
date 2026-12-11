# Аудит харнессов 0.1.3.4 — OpenHands и goose

**Дата:** 11.12.2026. **База сравнения:** `2f3ccc2` (v0.1.3-work). **Слот:** 0.1.3.4.

| Харнесс | Репозиторий | Лицензия | Commit SHA клона | Что именно клонировано |
|---|---|---|---|---|
| OpenHands | `github.com/All-Hands-AI/OpenHands` (редирект → `OpenHands/OpenHands`) | MIT | `73d5cea9f3712cc011cec6434dbd1833d066425b` | HEAD — **Agent Canvas** (React/TS контроль-центр). Python-агент вынесен в `OpenHands/software-agent-sdk` (agent-server); серверные факты — из официальной документации `docs.openhands.dev` |
| goose | `github.com/block/goose` (редирект → `aaif-goose/goose`) | Apache-2.0 | `69c60d3ab9ee847acb4c61d7dabcff13b1503b4a` | Rust-крейты (`crates/`), desktop (`ui/`), полная документация в `documentation/docs/` |

**Метод.** Оба клона — `--depth 1`, только чтение; код, скрипты и CLI конкурентов не
исполнялись, ничего не устанавливалось. Официальная документация — WebFetch/скачивание
`.md`-версий (`docs.openhands.dev`, `goose-docs.ai`), локальные копии — в `shots/`.
Машинные выжимки (enum состояний, кадры протокола, списки маршрутов/провайдеров/команд) —
тоже в `shots/`. Все утверждения ниже помечены источником: `[OH: файл]` — клон OpenHands,
`[OH-docs: url]` — официальная документация, `[goose: файл]` — клон goose,
`[goose-docs: файл]` — документация внутри клона, `[ours: файл]` — наш worktree.

**Важная поправка к постановке слота.** В текущем HEAD OpenHands нет Python-агента,
LiteLLM-каталога, event stream `Action/Observation` и sandbox-провайдеров E2B/Daytona/Modal —
всё это переехало в SDK/agent-server. E2B и Daytona **не найдены** в текущем индексе
документации (`llms.txt`); из «облачных» бэкендов подтверждены Docker, Modal,
DigitalOcean Managed Agents, Kubernetes, Apptainer, SAIL, API sandbox, cloud/enterprise.
Цифра «85+ провайдеров» — это **заявка goose** (`README.md`: «connect to over 85 providers»),
а не OpenHands: у OpenHands каталог — LiteLLM («any model that is supported by litellm»),
фиксированного числа нет.

---

## 1. OpenHands (Agent Canvas + Agent Server)

### 1.1 Интерфейс

Agent Canvas — React Router-приложение (React 19.3.1, Zustand, React Query), адаптированное
из прежнего frontend OpenHands и говорящее напрямую с Agent Server `[OH: docs/architecture.md]`.

**Экраны (маршруты, `[OH: src/routes/]`, полный список — `shots/openhands-routes.txt`):**

- `home` / `index-home` / `launch` — запуск разговора, выбор бэкенда, репозитория, профиля агента;
- `conversation`, `conversation-panel`, `shared-conversation` — основной экран разговора;
- вкладки разговора: **files, commits, planner, terminal, browser, usage, project, tasklist**
  (`[OH: conversation-tab-ids.ts]`);
- `automations-list` / `automation-detail` / `automation-events` / `automation-git-sync` /
  `automation-setup-*` / `automation-templates` — автоматизации (расписание/webhook);
- `llm-settings`, `meta-llm-settings`, `runtime-settings`, `mcp-settings`, `mcp`,
  `secrets-settings`, `agent-settings`, `agent-profiles-settings`, `condenser-settings`,
  `experimental-settings`, `app-settings`;
- `extensions-hub`, `marketplace`, `factories-list` / `factory-detail` / `factory-worklogs`,
  `project`, `browser-tab`, `files-tab`, `commits-tab`, `planner-tab`, `device-verify`.

**Состояния агента — 13 значений** (`[OH: src/types/agent-state.tsx]`):
`loading`, `init`, `running`, `awaiting_user_input`, `paused`, `stopped`, `finished`,
`rejected`, `error`, `rate_limited`, `awaiting_user_confirmation`, `user_confirmed`,
`user_rejected`. Отдельно помечены «стартующие» (`init`, `loading`) и «неактивные»
(`init`, `loading`, `error`; `stopped` намеренно оставлен активным, чтобы вкладки не исчезали).

**Поведение UI, влияющее на восприятие:**

- **Confirmation mode** — иконка замка в чате, если включён `settings.confirmation_mode`
  (`[OH: confirmation-mode-enabled.tsx]`);
- **Восстановление связи** — баннер «reconnecting» с кнопкой «Retry» после grace-периода
  (`[OH: connection-recovery-notice.tsx]`, `use-connection-error-grace-period`);
- **Стриминг** — кадры `item_started` / `delta` / `item_aborted` рисуют текст и reasoning
  по мере поступления, не дожидаясь durable-события (`[OH: session-frames.ts]`);
- **Переключение бэкендов** — «Manage Backends»: имя, host URL, API key; настройки, LLM,
  MCP и автоматизации **привязаны к активному бэкенду**; в public-режиме ключ вводится
  на экране входа (`[OH-docs: …/agent-canvas/backends.md]`, `[OH: docs/SELF_HOSTING.md]`);
- **LLM-профили** — переключатель в поле ввода и `/model`; смена модели посреди
  разговора сохраняет историю, workspace и состояние задачи (`[OH-docs: …/llm-profiles.md]`).

**Вывод по интерфейсу.** Это dashboard-first продукт: большой экран управления
разговорами/автоматизациями/бэкендами. Наш `surfaces.py` фиксирует обратное —
продукт харнесс, CLI/TUI primary, web тонкий, панель — internal fleet view вне OSS
(`[ours: harness/src/harness/surfaces.py]`, `[ours: harness/README.md]`).

### 1.2 Функциональность

**Мультиагентность — три разных механизма:**

1. **TaskToolSet в SDK** (`[OH-docs: sdk/guides/task-tool-set.md]`). Родитель вызывает
   инструмент `Task` с параметрами `prompt`, `subagent_type` (по умолчанию `"default"`),
   `description`, `resume` (task ID прошлого вызова). Каждый вызов создаёт «fresh
   sub-agent and conversation»; субагент выполняется синхронно, родитель ждёт; независимые
   вызовы могут идти параллельно через `tool_concurrency_limit`. Результат —
   `TaskObservation` с `task_id` (`task_00000001`), `subagent`, `status`
   (`completed`/`error`), `text`. `resume` перезагружает полную историю. Типы субагентов
   регистрируются `register_agent(name, factory_func, description)`; есть `DelegateTool`
   как «retired».
2. **Child conversations в Agent Canvas** (`[OH: src/services/child-conversation-launch.ts]`,
   `[OH: src/constants/child-conversation.ts]`). Инструмент `launch_child_conversation`:
   `target` = `local` | `cloud`; `isolation` = `worktree` | `shared` (только local);
   `task` обязателен и должен быть самодостаточным брифом; `repository`/`branch` — только
   cloud. Локальный ребёнок наследует workspace родителя и режет `git worktree`; если
   workspace — scratch-каталог без коммитов, запуск **деградирует в `shared` с явной
   `isolation_note`** («siblings may conflict»). Cloud-ребёнок всегда в своём sandbox;
   старт асинхронный, id появляется после READY, ожидание ограничено 180 с. Связь
   parent/child сохраняется на сервере (`parent_conversation_id`, agent-server ≥ 1.37.1),
   иначе возвращается `parent_link_note`.
3. **ACP-агенты как внешние агенты** (`[OH: docs/ACP_AGENTS.md]`). Agent Server спавнит
   CLI-субагент (`claude-agent-acp`, `codex-acp`, `gemini-cli --acp`, `pi-acp`,
   `opencode-ai acp`) и общается JSON-RPC по stdio; внешний агент владеет своим LLM,
   инструментами и исполнением, Canvas только шлёт ходы и рисует ответы. Выбор агента
   хранится **на бэкенд**; на Cloud доступны только Claude Code/Codex/Gemini CLI.

**Skills — то, что в постановке слота названо microagents** (`[OH-docs: sdk/arch/skill.md]`):

- markdown + YAML frontmatter: `name`, `trigger` (`null` = always active), опционально
  `paths`, `mcp_tools`, `inputs`;
- **repo skills** — trigger `null`, живут в `AGENTS.md`, `.agents/skills/*.md`,
  `.cursorrules`, `agents.md`; подмешиваются в системный промпт каждый шаг;
- **keyword skills** — regex по сообщению пользователя;
- **task skills** — keyword-триггер с пользовательскими `inputs`;
- **path skills (rules)** — gitignore-глобы; срабатывают при чтении/правке/создании файла
  и инжектятся **в результат инструмента** (`ObservationEvent.extended_content`) блоком
  `<EXTRA_INFO>`, не в сообщение пользователя; zero baseline cost, dedupe «once per
  conversation»; `paths:` выигрывает у `triggers:`; ACP-разговоры rules не получают;
- динамические команды в скиллах: вывод обрезается на 50KB, код-блоки никогда не
  исполняются, ошибки — маркер `[Error: …]`.

**Остальное:** проекты, автоматизации (расписание/webhook, git-sync, шаблоны),
marketplace расширений, MCP-настройки, секреты, agent profiles, фабрики (factory
worklogs), browser/terminal/files/planner вкладки, встроенный VS Code (legacy; на cloud
убран) `[OH: src/routes/, canvas-ui.ts]`.

**Headless/CLI.** Отдельная страница документации прямо говорит: «The OpenHands CLI is no
longer actively maintained»; запуск — `openhands`, настройки в
`~/.openhands/agent_settings.json`, история в `~/.openhands/conversations`
(`[OH-docs: openhands/usage/cli]`). Актуальный локальный запуск — `npx @openhands/agent-canvas` с режимами
`--frontend-only`, `--backend-only`, `--public` `[OH: README.md]`. Отдельного
headless-JSON-режима в текущем репозитории нет.

### 1.3 Протокол действия

**Event stream** (`[OH-docs: sdk/arch/events.md]`, `[OH: src/types/agent-server/core/]`):

- `Event` — immutable Pydantic-модель с ID, timestamp, source; `LLMConvertibleEvent` имеет
  `to_llm_message()`;
- LLM-видимые: `MessageEvent`, `ActionEvent` (tool invocation + thought/reasoning/
  security_risk), `SystemPromptEvent` (промпт + схемы инструментов),
  `CondensationSummaryEvent`, `ObservationBaseEvent` → `ObservationEvent`,
  `UserRejectObservation`, `AgentErrorEvent`;
- внутренние: `ConversationStateUpdateEvent`, `CondensationRequest`, `Condensation`,
  `PauseEvent`;
- `ActionEvent` с общим `llm_response_id` группируются в одно сообщение с несколькими
  `tool_calls` (параллельный function calling); сохраняются thought-поля только первого;
- `source` (`user`/`agent`/`environment`) намеренно независим от LLM-роли;
- конденсация: `CondensationRequest` → `Condensation` (`forgotten_event_ids`, `summary`,
  `summary_offset`) → `CondensationSummaryEvent` как `role="user"`;
- ошибки: `AgentErrorEvent` — recoverable, tool-scoped; `ConversationErrorEvent` —
  не конвертируется, run loop уходит в ERROR и бросает `ConversationRunError`.

**Транспорт UI ↔ server** (`[OH: src/types/agent-server/session-frames.ts]`): WebSocket
`/sockets/session/{conversation_id}`; кадры `sync` (диапазон seq перед replay), `durable`
(persisted event + `seq`), `transient` (published, не persisted), `item_started` (id
будущего durable-события), `delta` (masked increment, `order` монотонен на пару
item/attempt), `item_aborted` (поток закончился без durable), `error` (проблема сокета,
отличается от durable-ошибки разговора). URL — версия протокола, handshake нет; неизвестные
кадры положено игнорировать.

**Согласование действий.** `confirmation_mode` в настройках; у `ActionEvent` есть
`security_risk`; MCP-аннотация `readOnlyHint=true` заставляет адаптер **убрать** поле
`security_risk` из схемы для LLM, но это «hints, not enforcement guarantees» —
`destructiveHint` сам по себе не включает подтверждение, решает security analyzer и
confirmation policy (`[OH-docs: sdk/arch/mcp.md]`).

### 1.4 Sandbox и изоляция

| Бэкенд | Что изолирует | Факты |
|---|---|---|
| **Local** | ничего: агент с полным доступом к ФС хоста | предупреждение в README и SELF_HOSTING |
| **Docker** | контейнер на разговор; «complete isolation from the host system» | `DockerWorkspace`, образ `ghcr.io/openhands/agent-server:latest-python`; `RUNTIME` (legacy), `SANDBOX_VOLUMES=host:container[:mode]`, `AGENT_SERVER_USE_HOST_NETWORK` (только один sandbox), порты `host_port+1` (VS Code) / `+2` (VNC) `[OH-docs: sdk/guides/agent-server/docker-sandbox.md]` |
| **Modal** | контейнер Modal; без nested Docker, код исполняется прямо в ФС контейнера | 2 vCPU/4 GB, `max_containers=1` (SQLite + in-memory state не шарятся), 10 inputs на контейнер, `~$0.14/hr`, scale-to-zero с cold start 10–30 с `[OH-docs: …/backend-setup/modal.md]` |
| **DigitalOcean Managed Agents** | «each session runs in its own DigitalOcean sandbox», пауза при простое | вход через Providers, disconnect/stop session `[OH-docs: …/backends.md]` |
| **Remote/VM/Cloud/Enterprise** | внешний agent-server, доступ по host URL + API key | `[OH-docs: …/backend-setup/{remote,vm,cloud}.md]` |
| **Kubernetes / Apptainer / SAIL / API sandbox** | варианты SDK | `[OH-docs: llms.txt]` |

**E2B и Daytona в текущем индексе документации отсутствуют.** Если они и были в старом
OpenHands, в актуальном продукте их место заняли Docker/Modal/DigitalOcean/K8s.

**Безопасность развёртывания** (`[OH: docs/SELF_HOSTING.md]`): public-режим требует
`LOCAL_BACKEND_API_KEY`, каждый `/api/*` несёт `X-Session-API-Key`; всё слушает
`127.0.0.1`, наружу — только nginx/TLS; OpenVSCode отдаётся под тем же origin, поэтому
скрипт в редакторе может читать `localStorage` с ключами **всех** бэкендов (issue #16492);
ACP-разрешения в SDK **автоматически выдаются** — «you must trust the server»
(`[OH-docs: sdk/guides/agent-acp.md]`).

### 1.5 Провайдеры/модели

- Каталог — **LiteLLM**: «The model can be any model that is supported by litellm»;
  проверенные — OpenHands provider, Anthropic, OpenAI, Mistral AI; для остальных —
  «Custom Model» с префиксом провайдера и Base URL (`[OH-docs: …/settings/llm-settings]`).
- **LLM-профили**: сохранённые конфигурации, переключение посреди разговора, `/model`
  (список) и `/model <name>`; профиль можно менять и агенту через `SwitchLLMTool`
  (`switch_llm`); в одной из версий документации — «up to 10 LLM profiles per account»
  (`[OH-docs: …/agent-canvas/llm-profiles.md]`, `[OH-docs: …/settings/llm-settings]`).
- **Provider Connections** — только на локальных agent-server бэкендах; на Cloud панель
  скрыта, админ задаёт активный профиль организации (`[OH-docs: …/llm-profiles.md]`).
- Локальные OpenAI-совместимые серверы: LM Studio, Ollama, vLLM, SGLang; OpenRouter;
  `litellm_proxy/` префикс; ACP-агенты (Claude Code/Codex/Gemini CLI) со своим доступом
  к моделям.
- **Фиксированного числа провайдеров нет**; «85+» — не про OpenHands.

### 1.6 Обработка ошибок

- **Разделение ошибок**: tool-scoped `AgentErrorEvent` (уходит модели, работа продолжается)
  vs `ConversationErrorEvent` (run loop → ERROR, `ConversationRunError`)
  (`[OH-docs: sdk/arch/events.md]`).
- **Состояния**: `rate_limited`, `paused`, `awaiting_user_confirmation`,
  `user_rejected` — отдельные состояния UI, а не текст ошибки (`[OH: agent-state.tsx]`).
- **Обрыв связи**: grace-период, баннер «still reconnecting», кнопка Retry
  (`[OH: connection-recovery-notice.tsx]`).
- **Ошибки запуска ребёнка**: валидация параметров до запуска с «corrective guidance»;
  при невозможности worktree — fallback `shared` с объяснением; cloud-start ограничен
  180 с и возвращает `start_task_id`, если sandbox ещё провижинится
  (`[OH: child-conversation-launch.ts]`).
- **Ошибки конфигурации LLM**: сохранение профиля валидируется бэкендом, невалидный
  конфиг блокируется (`[OH-docs: …/llm-profiles.md]`).
- **ACP**: неподдерживаемые поля (`tools`, `mcp_config`, `condenser`, `critic`) дают
  `NotImplementedError` на инициализации; обычный Agent к ACP-разговору не привязать
  (`[OH-docs: sdk/guides/agent-acp.md]`).
- Провайдерные ретраи в этом репозитории не видны (живут в SDK); непроверенное не
  заявляем.

---

## 2. goose (oi-kit + goose)

### 2.1 Интерфейс

**Два основных интерфейса:** desktop (Electron + React) и CLI (Rust, `rustyline`).

**Desktop** (`[goose: ui/desktop/src/components/]`): sidebar (`GooseSidebar`), чат
(`BaseChat`, `MessageList`, `MessageQueue`, `ChatInputCard`), `ExtensionInstallModal`,
`RecipeConsentModal`, `ElicitationRequest`, `Hub`, `LauncherView`, `context_xray`,
MCP-apps, настройки: `providers`, `models`, `permission`, `security`, `chat`, `keyboard`,
`mode`, `localInference`, `response_styles`, `app`, `auth`, `extensions`, `config`,
`prompts`.

**CLI** (`[goose: crates/goose-cli/src/cli.rs]`, полный список — `shots/goose-cli-surface.txt`):

- `goose session` — интерактивный чат; `--resume` (последняя или по `--name`/`--session-id`),
  `--fork` (копия истории в новую сессию), `--edit` (правка истории в `$EDITOR`),
  `--history`, `--system`, `--max-turns`, `--max-tool-repetitions`, `--container`,
  `--with-extension`, `--with-streamable-http-extension`, `--with-builtin`, `--no-profile`;
- `goose run` — headless: `--instructions FILE`, `--text`, `--recipe`, `--output-format
  text|json|stream-json`, `--quiet`;
- `goose acp` — ACP-агент на stdio; `goose serve` — ACP по HTTP/WebSocket
  (`http://127.0.0.1:3284/acp`, `X-Secret-Key`);
- `goose schedule` (add/list/remove/sessions/run-now/cron-help), `goose mcp` (запуск
  встроенных MCP-серверов), `goose recipe` (validate/deeplink/open/list), `goose skills`,
  `goose plugin` (git-backed install/update/list), `goose gateway` (status/start/stop/pair),
  `goose roam` (P2P), `goose configure`, `goose info`, `goose doctor`, `goose update`,
  `goose completion`;
- клавиши: `Ctrl+C` — очистить строку / прервать запрос / выйти; `Ctrl+J` — новая строка;
  `Ctrl+R` — reverse-search истории, `Ctrl+S` — вперёд, `Esc` — отмена
  (`[goose-docs: guides/goose-cli-commands.md]`).

**Resume/сессии**: сессии в SQLite (`sessions`, `messages`, `usage_ledger`,
`schema_version`, `threads`) `[goose: crates/goose/src/session/session_manager.rs]`;
`session list/remove/rename/export/import` (импорт Claude Code/Codex/Pi `.jsonl`).

**Desktop ↔ backend**: desktop говорит со своим backend **по ACP** — тем же протоколом,
что и сторонние клиенты (`[goose: README.md]`, `[goose-docs: oi-kit/acp]`). По постановке
слота это эталонная реализация ACP для Zed; в клоне подтверждается роль ACP как основного
протокола, упоминание Zed в прочитанных файлах не встречается.

### 2.2 Функциональность

**MCP/extensions** (`[goose: crates/goose/src/agents/extension_config.rs]`,
`crates/goose-mcp/`):

- типы: `builtin` (встроенный MCP-сервер в бинаре), `platform` (прямой доступ к агенту,
  работает в процессе), `external` (`stdio` или `streamable_http`);
- встроенные серверы: `developer` (по умолчанию), `memory`, `autovisualiser`,
  `computercontroller`, `peekaboo` (macOS), `tutorial`;
- platform extensions: `scheduler`, `chatrecall`, `code_execution`, `todo`, `summon`,
  `tom`, `analyze`, `summarize`, `apps`, `ext_manager`;
- инструменты называются `{extension}__{tool}`, у расширения есть `available_tools`,
  таймаут, `--no-profile` отключает пользовательские расширения;
- MCP-аннотации (`readOnlyHint`, `destructiveHint`, …) используются permission-слоем.

**Recipes** (`[goose: crates/goose/src/recipe/mod.rs]`, `[goose-docs: guides/recipes/recipe-reference.md]`):

- YAML/JSON: `version`, `title`, `description`, `instructions`/`prompt`, `extensions`,
  `settings`, `activities`, `author`, `parameters`, `response`, `retry`, `subrecipes`;
- `retry`: `max_retries`, `checks` (`SuccessCheck::Shell` — shell-команда), `on_failure`,
  `timeout_seconds` (default 300), `on_failure_timeout_seconds` (default 600)
  (`[goose: crates/goose/src/agents/types.rs]`, `retry.rs`);
- deeplink, валидация, `goose run --recipe`, шаблоны с параметрами, subrecipes
  (в т.ч. параллельные — tutorial `subrecipes-in-parallel`).

**goosehints** (`[goose: crates/goose/src/hints/load_hints.rs]`,
`[goose-docs: guides/context-engineering/using-goosehints.md]`):

- имена: `.goosehints` и `AGENTS.md` (переопределяются `CONTEXT_FILE_NAMES`);
- глобальный `~/.config/goose/.goosehints` + локальные по иерархии; локальные
  приоритетнее при конфликте;
- hints на старте сессии попадают в системный промпт **каждый запрос**; hints вложенных
  каталогов доставляются **один раз** вместе с результатом инструмента, впервые
  коснувшегося каталога; импорт файлов по ссылкам, gitignore-границы.

**Skills**: `crates/goose/src/skills` (builtin, supporting_files), CLI `goose skills`.

**Plugins**: git-backed install/update/list (`crates/goose-cli/src/commands/plugin.rs`).

**Субагенты**: `SessionType::SubAgent`, у сессии-субагента сохранён recipe, `max_turns`,
provider/model; `summon` собирает recipe из шаблона и запускает сессию
(`[goose: agents/subagent_handler.rs]`, `platform_extensions/summon.rs`).

**Scheduler** (`[goose: crates/goose/src/scheduler/]`): `tokio-cron-scheduler`, 6-полевой
cron (legacy 5-полевой конвертируется), поля `paused`, `currently_running`,
`current_session_id`, `parameters`, `recipe_base_dir`; `goose schedule add/list/remove/
sessions/run-now`; рецепт копируется в `scheduled_recipes/`, относительные пути
разрешаются от исходного дерева.

**Gateway/Roam/Serve**: внешние платформенные интеграции (pairing), P2P-агенты,
ACP-сервер по HTTP/WS.

### 2.3 Протокол действия (ACP и MCP)

**ACP** (`[goose-docs: oi-kit/acp]`, `[goose: crates/goose/src/acp/server.rs]`):

- `goose acp` — JSON-RPC по stdio, stderr только для логов; клиент управляет lifetime
  процесса;
- `initialize` согласует версию протокола и capabilities; `session.new` принимает
  абсолютный рабочий каталог и список `mcpServers`; `session.prompt`; `session.load`
  переигрывает историю теми же уведомлениями; `session.cancel` вместо убийства процесса;
- во время хода идут `session/update`: `agent_message_chunk`, `tool_call`
  (`title`, `toolCallId`), `tool_call_update` (`status`); ответ на prompt содержит только
  stop reason — вывод приходит уведомлениями, ждать ответа перед показом нельзя;
- `session.requestPermission` — клиент показывает варианты и возвращает выбор; в примере
  возвращается cancelled; «Permission callbacks are not a sandbox»;
- `goose serve` — ACP по HTTP/WebSocket, `X-Secret-Key` (или token query для браузерных
  WS), origin-allowlist; секрет нельзя класть в публичный frontend;
- goose-специфичные расширения протокола — `goose-acp-types` (custom notifications/
  requests), MCP-apps proxy.

**ACP-агенты как провайдеры** (`[goose-docs: guides/acp-providers.md]`,
`crates/goose/src/providers/{claude_acp,codex_acp,copilot_acp,cursor_agent,gemini_cli,pi_acp,
amp_acp}.rs`): Claude Code, Codex, Copilot, Cursor Agent, Gemini CLI, Pi, Amp подключаются
как провайдеры; goose-расширения передаются агенту как MCP-серверы; ACP-агент владеет
своим LLM/инструментами.

**MCP**: `rmcp`, stdio и streamable HTTP; инструменты с аннотациями; permission-слой
(`permission_inspector.rs`, `permission_judge.rs`): LLM-судья определяет read-only
запросы, `PermissionLevel` на инструмент, `GooseMode` = `Auto` (авто-одобрение),
`Approve` (спрашивать каждый вызов), `SmartApprove` (только чувствительные)
(`[goose: crates/oi-kit-provider-types/src/goose_mode.rs]`).

### 2.4 Sandbox и изоляция

**Собственного sandbox-бэкенда у goose нет.** Агент исполняет инструменты на хосте;
граница — permission-режимы и подтверждения. `--container` запускает **расширения**
(stdio и builtin) внутри указанного Docker-контейнера, а не самого агента
(`[goose: cli.rs]`: «Run extensions (stdio and built-in) inside the specified container»).

Дополнительные слои:

- `permission/` — уровни, smart approve, LLM-судья read-only;
- `security/` — prompt-injection scanner (опционально, `SECURITY_PROMPT_ENABLED`),
  egress inspector, adversary inspector, patterns (`[goose: crates/goose/src/security/]`);
- секреты, присланные ACP-клиентом, держатся только в памяти процесса
  (`GOOSE_CLIENT_SECRET_*`) и не пишутся на диск
  (`[goose: agents/extension_config.rs]`);
- `goose serve` требует секрет; браузерные WS — token query + origin allowlist.

**Сравнение с нами:** наша REPO-04 — netns-изоляция сети для исполнения инструментов,
плюс отсутствие `shell`-действия в харнессе (T-32) и браузер только через артефакты
(`[ours: docs/harness/КОНТРАКТ-ПОВЕДЕНИЯ.md §3, §5]`). У goose изоляции исполнения нет
вообще; у OpenHands — контейнер/VM на разговор. Это разные модели угроз: наша уже,
их — глубже по ФС.

### 2.5 Провайдеры/модели

- `README.md`: «connect to **over 85 providers**, including Anthropic, OpenAI, Gemini,
  OpenRouter, and Amazon Bedrock» (`[goose: README.md]`, `shots/goose-readme.md`);
- таблица документации содержит **52 именованных** провайдера
  (`[goose-docs: getting-started/providers.md]`), файлов в каталоге `providers/` — **62**
  (`[goose: crates/goose/src/providers/]`, `shots/goose-provider-files.txt`); разница —
  базовые/служебные модули, алиасы, локальные раннеры, ACP-провайдеры и
  OpenAI-совместимые варианты;
- локальный инференс **в процессе** (без Ollama/сервера), Ollama, LM Studio, vLLM,
  Docker Model Runner, Ramalama, Lemonade, llmman;
- OAuth device flow (GitHub Copilot, xAI, Gemini OAuth), Azure/GCP ADC, Bedrock,
  Databricks, Vertex, Snowflake, SageMaker TGI;
- LiteLLM-провайдер, OpenRouter, AI/ML API (300+ моделей за одним ключом), Routstr,
  Venice, Cerebras и др.;
- ACP-провайдеры (Claude Code, Codex, Copilot, Cursor Agent, Gemini CLI, Pi, Amp);
- provider inventory service с планами обновления и причинами пропуска
  (`crates/goose/src/providers/inventory/`).

### 2.6 Обработка ошибок

- **OutputTokenLimitTracker** (`[goose: crates/goose/src/output_token_limit.rs]`):
  классифицирует остановку по лимиту вывода на `Partial` (видимый вывод был),
  `Empty` (ничего не пришло) и `Reasoning` (reasoning съел бюджет) — чтобы клиент
  отличил частичный ответ от пустого.
- **Петли**: `--max-turns` (default 1000 ходов без пользователя), `--max-tool-repetitions`
  (столько же одинаковых вызовов подряд — стоп).
- **Ретраи рецептов**: `max_retries` + shell success checks + `on_failure` + таймауты
  (`[goose: agents/retry.rs]`).
- **Большие ответы**: текст > 200 000 символов пишется в temp-файл, в контекст уходит
  ссылка и размер (`[goose: agents/large_response_handler.rs]`).
- **Контекст**: авто-компакция с порогом, **ограниченным 225 000 токенов** «под
  long-context price tier» (в коде оговорено: «This is not a maximum request size» —
  это триггер компакции, а не максимум запроса) (`[goose: context_mgmt/mod.rs]`). Для нас
  это всё равно токен-порог — конфликт с A20, не берём.
- **Диагностика**: `goose doctor`, `goose diagnostics`, session diagnostics; в desktop —
  ErrorBoundary; провайдерные auth-ошибки перечитывают ADC-файл, при исчезновении
  креденшела — fail, без fallback на VM service account
  (`[goose-docs: getting-started/providers.md]`).

---

## 3. Сравнение с Sqwidix

| Область | У нас (`[ours: …]`) | OpenHands | goose | Вывод |
|---|---|---|---|---|
| **Поверхность** | харнесс-first: `cli`/`tui` primary, `web` тонкий optional, `panel` internal вне OSS (`surfaces.py`, `harness/README.md`) | dashboard-first Agent Canvas (React) | desktop-first + CLI | Наша граница продукта — самая строгая; их панели — весь продукт |
| **Мультиагентность** | `spawn`/`wait_children`, роли, `max_depth`/`max_children`, права ребёнка = пересечение; распределённые задачи с lease/epoch (`КОНТРАКТ §5`, `distributed/`) | TaskToolSet (sync, resume по task_id), child conversations (local/cloud, worktree/shared), ACP-агенты | subagent-сессии с recipe+max_turns, summon, параллельные subrecipes | У нас — планировщик и fencing; у них — проще и больше UX-обвязки делегирования |
| **Планировщик** | registry → scaling → admission → placer → lease → worktree (`orchestrator.py`, 15 файлов, ~3400 строк) | нет; контейнер/VM на разговор | нет; cron-планировщик рецептов (`scheduler/`) | Наш distributed — уникален; вопрос нужности — в §4 |
| **Sandbox** | netns-изоляция (REPO-04), нет shell-действия, браузер в артефакты | Docker/Modal/DigitalOcean/K8s/VM/cloud; E2B/Daytona нет | sandbox нет; `--container` только для расширений | Разные модели угроз; наш уже, их глубже |
| **MCP** | только stdio; allowlist на сервер; запрет в read_only/waiting_plan/read-only субагенте; redact; 16KB → артефакт (`mcp.py`) | stdio/HTTP; hints не enforcement; readOnlyHint убирает security_risk | stdio/streamable HTTP; builtin/platform/external; permission-слой | Наш гейт строже; их транспорты шире |
| **Провайдеры** | 3 маршрута (ZakAPI/DotAi/local) + fallback/mini, `zb/own` refs, availability=unknown (`execution_policy.py`) | LiteLLM «any model», профили, `/model`, SwitchLLMTool | 85+ (README), 52 именованных в таблице, 62 файла в `providers/`, локальный инференс, ACP-провайдеры | Их каталоги шире; наш — осознанно узкий (A16/B4/B45–B50) |
| **Approvals/JEV** | JEV: пороги 0.6/0.4, «почти-нет» ×3, fail-closed при сбое моста, агрегаты в `jev.log` (`jev.py`) | confirmation_mode + security analyzer + `security_risk` | GooseMode Auto/Approve/SmartApprove + LLM-судья read-only + scanners | Наш — детерминированный гейт; их — UX-подтверждения |
| **Resume** | только прерванный запуск, чекпоинт каждые 10 шагов, `died/unknown` квитанции (`handoff.py`) | replay event log, pause/resume | `--resume/--fork/--edit/--history`, SQLite-сессии | Наш resume честнее к неопределённости; их — богаче по UX |
| **Ошибки** | 5 ошибок протокола подряд → стоп; пустой ответ/не-JSON — ошибка; бюджет до вызова (`КОНТРАКТ §2, §7`) | AgentError vs ConversationError; rate_limited; retry UI | Partial/Empty/Reasoning; max_turns 1000; retry checks | Наш — строгий протокол; их — классификация лимитов вывода (идея S134-11) |

---

## 4. Аудит лишнего

Что Sqwidix тащит, а оба конкурента обходятся без этого. Оценка — нужность для нашего
продукта, а не «удалить всё».

### 4.1 `distributed/` — 15 файлов, ~3400 строк

`orchestrator.py` (533), `store.py` (563), `model.py` (384), `__main__.py` (514),
`scaling.py` (218), `placer.py` (184), `executor.py` (156), `worktree.py` (153),
`leases.py` (137), `pull.py` (131), `registry.py` (123), `process.py` (103),
`admission.py` (91), `__init__.py` (73), `errors.py` (39).

Конкуренты:

- OpenHands: делегирование — один инструмент `Task` в SDK + `child-conversation-launch.ts`
  (554 строки TS) + константы (37); планировщика, лидов, admission, placer, autoscaler нет;
- goose: `subagent_handler.rs` (398) + `subagent_execution_tool` (~227) + recipe-сессии;
  планировщик — только cron рецептов, без ресурсов и размещения.

**Вывод.** Наши lease/epoch, admission по измеренным фактам, age-fair placer и
autoscaler — **лишние для локального однопользовательского харнесса** и **оправданы
только серверным/многонодовым режимом**, который у конкурентов отсутствует как класс.
Держать за существующим гейтом `harness.distributed` (уже так), не расширять в 0.1.4.0,
не тащить в ядро локального `run`. Это не «удалить», а «не развивать без серверной
потребности».

### 4.2 `check_catalog.py` (77) + `check_presets.py` (237)

Шесть управляемых пресетов (`pytest`, `typecheck`, `test`, `build`, `git-status`,
`git-diff`), серверная авторитетная копия, клиентская валидация, digest, deadline ≤ 600 с,
cleanup ≤ 100. У конкурентов аналога нет: goose даёт произвольные shell-команды в
`retry.checks` рецепта, OpenHands пресетов не имеет (агент сам запускает тесты).

**Вывод.** Наше — не лишнее: это единственный способ выполнить B40 («не объявлять успех
по exit code») и не дать агенту произвольный shell. Оставить; не расширять список
пресетов без нужды.

### 4.3 JEV (284) + arbiter (91)

У конкурентов: goose — LLM-судья read-only + режимы approve + scanners; OpenHands —
confirmation mode + security analyzer. Наш JEV — детерминированные пороги, серия
«почти-нет», fail-closed, агрегаты. `arbiter` (эскалация после 2 расхождений
reviewer/implementer, REV-03) — аналога нет ни у кого.

**Вывод.** JEV оправдан (B31, безопасность важнее непрерывности). Arbiter — наш
уникальный механизм, но и самый «лишний» по сравнению с конкурентами: держать, пока
review-поток используется; не расширять.

### 4.4 Состав CLI — 23 команды

У нас: `review`, `cycle`, `diagnostics`, `desktop-workspace`, `run`, `chat`, `surfaces`,
`sync`, `sessions`, `handoff`, `sidecar`, `server`, `self-install`, `parity`,
`desktop-resources`, `execution-policy`, `plan`, `doctor`, `init`, `status`, `cancel`,
`skills`, `code-search` (`[ours: shots/ours-help.txt]`). У goose — ~16 подкоманд, у
OpenHands — одна устаревшая CLI + npm-лаунчер.

Кандидаты в «лишнее»: `desktop-workspace`, `desktop-resources`, `sidecar`, `parity`,
`execution-policy`, `cycle`, `diagnostics`. У каждой есть потребитель (Desktop inspector,
owner API, sidecar-протокол SID-07), но их **семь** — это треть поверхности, которая
нужна не пользователю харнесса, а нашей панели/десктопу. Конкуренты такой пласт держат
вне CLI (в сервере/UI).

**Вывод.** Не удалять (есть контракты), но: (а) не добавлять новые служебные команды в
CLI без нужды; (б) в `surfaces.py` уже разделены primary/optional/internal — держать
служебные команды вне primary-списка; (в) в 0.1.4.0 не расширять.

### 4.5 Прочее, чего у конкурентов нет

- `handoff.py` + `breakage_report.py` + `progress_heartbeat.py` — маленькие, закрывают
  T-34/B16; не лишнее.
- `plan_ingest.py` — детерминированное разложение планов; аналога нет; не лишнее.
- `surfaces.py` + `oss_manifest.py` — наша граница OSS/private; у конкурентов её нет,
  потому что у них весь продукт — панель; это дифференциатор, не лишнее.
- `rust_supervisor.rs` + `rust_profile.py` — Python-ядро с Rust-надзирателем; у goose
  всё на Rust, у OpenHands — Python/TS. Дублирование рантаймов — потенциально лишнее,
  но это вне слота 0.1.3.4; зафиксировать в REMAINING.

---

## 5. У нас лучше

1. **Многонодовый планировщик с fencing.** `leases.py`: TTL 30 с, heartbeat 5 с, epoch
   только вперёд, `verify()` перед принятием любого completion; `orchestrator.py`
   отбрасывает stale completion и восстанавливает задачу после expiry. У OpenHands
   (TaskToolSet/child conversations) и goose (subagent-сессии) лидов и epoch нет вообще —
   потерянный процесс не отсекается, а просто завершает разговор.
2. **Admission по измеренным фактам.** `admission.py` вычитает зарезервированную RAM из
   измеренной свободной, резервирует headroom, считает load per core, слоты и бюджет;
   каждый отказ — стабильный `RejectReason` + человеческая деталь. У конкурентов
   admission нет: контейнер либо провижинится целиком, либо агент просто работает.
3. **Fail-closed MCP-гейт.** `mcp.py`: только stdio, allowlist инструментов на сервер,
   запрет MCP в `read_only`, до утверждения плана и для read-only субагента, redact,
   вывод > 16KB — в артефакт. У goose streamable HTTP разрешён широко, у OpenHands
   `readOnlyHint` — «hint, not enforcement».
4. **Детерминированный JEV.** Пороги 0.6/0.4 зашиты в код, «почти-нет» ×3 на одно
   действие, при сбое моста опасное блокируется, агрегаты в `jev.log`. У goose
   SmartApprove и LLM-судья — эвристика без фиксированных порогов; у OpenHands
   confirmation mode бинарный.
5. **A20 — никаких токен-лимитов.** Наш контракт: по умолчанию мягких лимитов нет,
   ограничивают время и шаги; `hard_usd` — предохранитель. У goose авто-компакция
   запускается по порогу, ограниченному 225k токенов, у OpenHands конденсация привязана
   к окну. Мы осознанно не вводим токен-пороги.
6. **Честный resume.** `handoff.py` различает живую попытку, `died` и `unknown`, не
   повторяет unknown-действия, ACK относится к квитанции, а не к сверке расходов. У goose
   `--resume/--fork` просто перезагружают историю; у OpenHands replay event log.
7. **Бюджет до вызова.** Резервы, `usd`/`hard_usd` на всё дерево, тарифы моделей,
   остановка без финального хода при `hard_usd` (`limits.py`, `КОНТРАКТ §2, §8`).
   Конкуренты показывают стоимость (OpenHands conversation stats, goose usage_ledger),
   но не резервируют и не отказывают до вызова.
8. **Граница продукта.** `surfaces.py`: панель — internal fleet view вне OSS, web —
   тонкий optional, primary — CLI/TUI. У OpenHands и goose панель/десктоп и есть продукт;
   нашей границы «харнесс, не дашборд» у них нет.
9. **Пресеты проверок с серверной валидацией.** `check_catalog.py`/`check_presets.py` —
   шесть имён, digest, deadline, cleanup; goose позволяет произвольный shell в
   `retry.checks`, OpenHands пресетов не имеет.
10. **Breakage reports и heartbeat.** `breakage_report.py` (cause/detail/action,
    идемпотентность, redaction, `delivered=False`) и `progress_heartbeat.py` — у
    конкурентов аналога нет.

---

## 6. Источники

**Клоны:** `/home/deck/.cache/harness-research-2026-12/openhands` (`73d5cea…`),
`/home/deck/.cache/harness-research-2026-12/goose` (`69c60d3…`).

**Официальная документация:** `docs.openhands.dev` (architecture, ACP agents, backends,
docker sandbox, Modal, LLM settings/profiles, skills arch, events arch, task tool set, CLI,
MCP arch, ACP agent), `goose-docs.ai` (ACP, recipes) + локальная `documentation/docs/` клона
goose (providers, goosehints, CLI commands, recipe reference, ACP providers).

**Наши источники:** `harness/src/harness/distributed/*`, `mcp.py`, `jev.py`, `arbiter.py`,
`check_catalog.py`, `check_presets.py`, `surfaces.py`, `execution_policy.py`, `handoff.py`,
`breakage_report.py`, `progress_heartbeat.py`, `docs/harness/КОНТРАКТ-ПОВЕДЕНИЯ.md`,
`docs/harness/ИСТОЧНИКИ-ИДЕЙ.md`, `harness/README.md`, `docs/sqwidix-v0.1.3/BENCHMARK-CORPUS.md`.

**Машинные материалы:** `shots/README.md` (источник каждого файла).
