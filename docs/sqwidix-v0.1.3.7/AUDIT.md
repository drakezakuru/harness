# Аудит 0.1.3.7 — Qwen Code и Kilo Code

Дата разбора: **2026-12-11**. База Sqwidix: `2f3ccc2` (ветка `harness-study/0.1.3.7-qwen-kilo`).

| Харнесс | Репозиторий | Лицензия | Commit клона | Дата коммита |
|---|---|---|---|---|
| Qwen Code | `https://github.com/QwenLM/qwen-code` | Apache-2.0 | `38e7794b1fae0f269b9c1fb377ad2c6d170215ac` (v0.29.9) | 2026-12-11 23:52 +0800 |
| Kilo Code | `https://github.com/Kilo-Org/kilocode` | MIT (© 2026 Kilo Code, © 2025 opencode) | `648e1936d3066ad8b165177cd296280d4a0551de` | 2026-12-11 16:22 +0100 |

Клоны: `/home/deck/.cache/harness-research-2026-12/qwen-code` (591 MB), `/home/deck/.cache/harness-research-2026-12/kilocode` (208 MB), `--depth 1`, только чтение. Код харнессов не исполнялся, ничего не устанавливалось. Машинные указатели на строки — `shots/qwen-feature-index.txt` и `shots/kilo-feature-index.txt`; копии официальных docs — `shots/`.

---

## 1. Qwen Code

### 1.1. Интерфейс

**Что это сейчас.** Терминальный агент, выросший из форка Gemini CLI v0.8.2. README прямо фиксирует: «This project was originally based on Google Gemini CLI v0.8.2… Starting from Qwen Code v0.1, we stopped syncing with upstream» (`README.md:240`). За 2026 год репозиторий стал мультиповерхностным: TUI, web-shell, desktop, mobile-shell, VS Code/Zed/JetBrains-расширения, ACP-мост, SDK (TS/Python/Java) и 13 chat-каналов (Telegram, DingTalk, WeChat, WeCom, Feishu, QQ, GitHub, GitLab, email, MS Teams, DWS, Aone, generic-webhook — `packages/channels/`).

**Командная поверхность.** В `packages/cli/src/ui/commands/` — 85 объявленных имён слэш-команд и подкоманд (машинный счёт: `grep "^  name: '"`). Ключевые для слота: `/arena`, `/goal`, `/goal-draft`, `/skills`, `/coordinate`, `/plan`, `/approval-mode`, `/extensions`, `/restore`, `/fork`, `/branch`, `/rewind`, `/loop` (последний — bundled skill, см. ниже).

**Режимы подтверждений — пять** (`docs/users/features/approval-mode.md:9-13`):

| Режим | Правки файлов | Shell | Смысл |
|---|---|---|---|
| Plan | нет (read-only) | нет | исследование и план |
| Ask Permissions (бывш. Default) | вручную | вручную | обычная работа |
| Auto-Edit | авто | вручную | ежедневные правки |
| Auto | классификатор | классификатор | LLM решает, что безопасно |
| YOLO | авто | авто | доверенная автоматизация |

Переключение — `Shift+Tab` (цикл plan → default → auto-edit → auto → yolo), статус-бар показывает режим. `/plan` — быстрый вход/выход, `/plan exit` восстанавливает предыдущий режим.

**Agent Arena.** `/arena --models qwen3.5-plus,glm-5,kimi-k2.5 "задача"`; без `--models` открывается диалог выбора моделей. До 5 агентов (`ARENA_MAX_AGENTS = 5`, `agents/arena/types.ts:15`). Каждый агент — полноценная независимая сессия в своём git-worktree `~/.qwen/arena/<session-id>/worktrees/<model-name>/`; worktree зеркалит staged/unstaged/untracked. В TUI — вкладки внизу: `Right`/`Left` переключают агентов, `Up` — фокус в ввод, `Down` — в таб-бар; статусы `● ✓ ✗ ○`. После финиша — сводка: длительность, раунды, токены, tool calls, общий/уникальный diff по файлам, approach summary; выбор победителя (`p` — превью, `d` — diff), победивший diff применяется в основной workspace, worktrees удаляются. Ограничения заявлены честно: только in-process, нет resume, максимум 5, нужен git-репозиторий (`docs/users/features/arena.md`, «Limitations»).

**Agent Team.** Включается `experimental.agentTeam: true` или `QWEN_CODE_ENABLE_AGENT_TEAM=1`. Пользовательский вход — bundled skill `/coordinate <цель>`: лидер создаёт команду, раздаёт до трёх независимых workstream, общается через team tools; воркеры по умолчанию read-only, при необходимости лидер выделяет один worktree одному writer'у и остаётся единственным, кто мержит в текущую ветку. В Agent View — вкладки тиммейтов, их approvals видны (`docs/users/features/multi-agent-coordination.md`).

**Goals.** `/goal <objective>` — сессия продолжает ходы, пока условие не выполнено. Подкоманды: `set`, `edit`, `pause`, `resume`, `clear`; `/goal-draft <intent>` — bundled skill, который пишет цель по шаблону `Outcome / Done when / Must not / Budget / On block / Context`. В футере — «пилюля» расхода `1.2k/30.0m`, статус-карточки с turn/active-time метрами (`docs/users/features/goals.md`). Создание/правка/resume требуют trusted workspace.

**`/loop`.** Это **cron-планировщик повторяющихся промптов**, а не «повтор до успеха»: `/loop 5m check the deployment…`, интервалы `s/m/h/d` (секунды округляются до минуты, `7m`/`90m` нормализуются), по умолчанию 10 минут; `/loop <command>` перезапускает команду/скилл; `/loop` без промпта — автономный «стюард» уже начатой работы; `/loop list`, `/loop clear`. Задачи session-scoped, в память не пишутся; у каналов — отдельный персистентный планировщик (`/loop add "0 9 * * *" post summary`, `list`, `cancel`, `inspect`). Источник: `docs/users/features/scheduled-tasks.md`, `packages/channels/base/src/ChannelBase.test.ts:11899+`.

**Маркетплейс.** У Qwen это **маркетплейс расширений**, не скиллов: `qwen extensions sources add|remove|update|list` (`packages/cli/src/commands/extensions/sources.ts`), источники в формате Claude (`.claude-plugin/marketplace.json`, `packages/core/src/extension/extensionManager.ts:1838`), установка из git/GitHub/local/архива, конвертеры Gemini/Claude/Qoder (`gemini-converter.ts`, `claude-converter.ts`, `qoder-converter.ts`). `/extensions explore` открывает `geminicli.com/extensions` или `claudemarketplaces.com` (`extensionsCommand.ts:26-29`). Скиллы же — локальные каталоги: project `.qwen/skills/`, personal `~/.qwen/skills/` и `~/.agents/skills/`, extension, bundled; приоритет project > personal > extension > bundled; скиллы расширения получают префикс `rust:pdf`; `/learn` дистиллирует docs/URL/видео в project-skill (`docs/users/features/skills.md`).

### 1.2. Функциональность

**Agent Teams (экспериментально, но код серьёзный).**
- `TeamManager` — 2392 строки (`packages/core/src/agents/team/TeamManager.ts`), типы — `types.ts` (212 строк).
- Персистентность: `~/.qwen/teams/{team}/config.json` (`TeamFile`: lead, `leadPid`, `teamAllowedPaths`, члены с `agentId = name@team`, `tmuxPaneId`, `subscriptions`, `planModeRequired`, `readOnly`, `mode`, `sessionId`); задачи — `~/.qwen/tasks/{team}/{id}.json` (`SwarmTask` со статусами `pending|in_progress|completed`, `blocks`/`blockedBy`); почта — `~/.qwen/teams/{team}/inboxes/{agent}.json`.
- `MAX_TEAMMATES = 10`, `LEADER_NAME = 'leader'` (`types.ts:180-183`).
- Бэкенды: `InProcessBackend` (693 строки), `TmuxBackend` (813), `ITermBackend` (431) — тиммейт может жить в отдельной панели терминала (`agents/backends/`).
- Инструменты команды (9): `team_create`, `team_delete`, `task_create`, `task_update`, `task_list`, `send_message`, `list_agents`, `request_shutdown`, `team_plan_approval` (`packages/core/src/tools/`, имена через `ToolNames`).
- Почта: in-process mutex + `proper-lockfile` (10 ретраев, 5–100 мс backoff), atomic write; типы сообщений: `shutdown_request/approved/rejected`, `plan_approval_request/response`, `task_assignment`; обычный текст идёт через `AgentInteractive.enqueueMessage()` (`agents/team/mailbox.ts:1-30`).
- Лидер: `requestPlanApproval` / `resolvePlanApprovalRequest`, `sendMessage`, `broadcast`, `requestShutdown` с ledger, `waitForTeammateActivity`, stall-порог 600 с, `abortStalledTeammates`, `buildTeamStatusSummary`.
- Reclaim «мёртвой» команды: `tryReclaimStaleTeam` по `leadPid` — иначе `wx`-создание каталога навсегда заклинило бы имя (`team-create.ts`).

**Arena.** `ArenaManager` — 1920 строк, `ArenaAgentClient` — 241, `diff-summary` — 141. Модель на агента, worktree на агента, статистика (раунды, токены in/out, tool calls успешные/провальные, duration), diff по файлам, `selectedWinner`, `applyAgentResult`, `getAgentDiff`, `switchToAgent`, `forwardInput`, `resizeAgents`, control-сигналы `shutdown|cancel` через `control.json`, статусы детей через `agents/<id>.json`. Сессия живёт в `ArenaSessionStatus`: initializing → running → idle → completed/cancelled/failed.

**Goals.** `GoalRuntime` — 1624 строки, `GoalVerifier` — 345, `GoalReducer` — 864, `GoalProtocol` — 602, `GoalPersistence` — 104. Механика:
- Цель хранится в журнале сессии (записи `goal_state`), восстанавливается `recoverGoalFromRecords`.
- Независимый verifier судит **только по транскрипту**: видимый вывод ассистента, результаты инструментов и сообщения пользователя — доказательства; текст цели и скрытые рассуждения — нет. Окно: 256 000 байт от свежего к старому, одна запись режется после 8 000 (`docs/users/features/goals.md`, «How a Goal is judged»). Нет доказательства — вердикт «not yet», цикл продолжается.
- Остановки: `GOAL_NO_PROGRESS_TURN_LIMIT = 3` (три хода подряд без судимого прогресса и без предложения), бюджеты turn/active-time, `GOAL_DEFAULT_TOKEN_BUDGET = 30_000_000` токенов на окно (по умолчанию!), caps 300M / 10 000 ходов / 7 суток (`config/goal-limits.ts`).
- Пауза всегда с причиной: interrupted, `/goal pause`, session token limit, turn failed, verifier timeout/failure, no-progress, limit (`goal-protocol.ts`, `goal-pause-reasons`).
- `propose_goal` — инструмент модели: диалог одобрения, привязка к ходу, отказ при активной Goal/plan mode/untrusted folder; subagent'ам не предлагается.

**`/loop`.** Bundled skill + cron-инструменты; `experimental.cron: false` или `QWEN_CODE_DISABLE_CRON=1` выключают. Автономный режим «стюард»: двигает только уже начатую работу, не выдумывает новую, не делает необратимое без явной авторизации, останавливается, когда всё стихло.

**Прочее, чего нет у нас:** 13 chat-каналов, computer-use (`cua-driver`), browser-use, voice input, LSP, hooks, Auto-Memory/`/memory`/`/remember`/`/forget`, `/compress-fast` без модели, `/rewind`/`/branch`/`/fork`, `/restore` (откат файлов к checkpoint перед tool call), batch-режим, ACP, managed-agent-server, SDK на трёх языках, 106 файлов инструментов (часть — хелперы).

**Qwen3-специфика в промпте.**
- Разные нотации примеров вызова инструмента по модели: `qwen-coder` — XML `<function=...>`, `qwen-vl` — JSON, `gemma4` — `<|tool_call>`, general — bracket-форма; выбор по regex `qwen[^-]*-coder`, `qwen[^-]*-vl`, `coder-model`, `gemma[-_]?4`, override `QWEN_CODE_TOOL_CALL_STYLE` (`core/prompts.ts:1337-1380`).
- Примеры и guidance-строки фильтруются по объявленным инструментам сессии: промпт не показывает вызов, которого модель не может сделать (`filterToolCallExamples`, `prompts.ts:330-400`).
- Провайдерные нюансы Qwen: DashScope-детект, `isQwenFamilyWireModel` (thinking/reasoning-поля), Qwen OAuth default model, каталог моделей с 1M контекстом для `qwen3-coder-plus`.

### 1.3. Протокол действия

- Цикл — классический ReAct с **нативным tool calling** (function calling), а не «один JSON-экшен». Планировщик вызовов — `core/coreToolScheduler.ts`, политика — hooks/permissions/approval mode.
- Один ход модели может содержать несколько tool calls; их число ограничивается `model.maxToolCallsPerTurn` (0 — выключить), дубликаты id ловятся отдельно (`services/turn-tool-call-cap.ts`, `telemetry/types.ts:552-561`).
- Plan mode — через инструменты `enterPlanMode`/`exitPlanMode` и системный reminder, запрещающий мутации до подтверждения плана; финальное одобрение плана не автоматизируется даже в YOLO.
- Команда: лидер вызывает `agent`-инструмент для тиммейта, общается `send_message`, ведёт доску `task_*`, одобряет планы `team_plan_approval`, гасит `request_shutdown`.
- Arena: каждый агент — отдельный процесс/сессия со своим PTY; ввод пользователя форвардится активному агенту; управление — через файлы статуса/контроля, не через сеть.

### 1.4. Обработка ошибок

- **Ретраи модели:** `DEFAULT_MAX_ATTEMPTS = 7` с классификацией ошибок (`retryErrorClassification.ts`, `retryPolicy.ts`, `retry.ts`, `retry-wait.ts`), backoff и отдельной обработкой «повторить после паузы».
- **Детект зацикливания:** `GLOBAL_TOOL_CALL_DUPLICATE` (провайдер повторил уже исполненный id) и `TURN_TOOL_CALL_CAP`; пользователю — внятное сообщение с подсказкой поднять/выключить cap (`cli/src/utils/loop-detected-message.ts`).
- **Goals:** пауза с причиной вместо молчаливого стопа; verifier-сбой = пауза, не «готово»; no-progress 3; лимиты — отдельные причины.
- **Teams:** упавший/зависший тиммейт — stall 600 с, `abortStalledTeammates`, `ShutdownLedger`, «ghost member» тесты; stale team переиспользуется по PID лидера.
- **Arena:** ошибка агента фиксируется в `ArenaAgentResult.error`, сессия может завершиться `FAILED`; при падении терминала worktrees остаются на диске — чистить `git worktree prune` (заявленное ограничение).
- **Расширения:** конвертеры и много-версионная установка; несовместимый манифест — ошибка установки, а не тихое понижение.

---

## 2. Kilo Code

### 2.1. Интерфейс

**Что это сейчас — важная поправка к брифу слота.** Kilo Code в этом коммите — не только VS Code-расширение линии Cline/Roo. Это монорепо из четырёх продуктов (`AGENTS.md:45-52`):

| Продукт | Пакет | Что это |
|---|---|---|
| Kilo CLI | `packages/opencode/` | Ядро: TUI, `kilo run`, `kilo serve`. **Форк upstream OpenCode** (`AGENTS.md:177`) |
| VS Code Extension | `packages/kilo-vscode/` | Тонкий клиент: бандлит CLI-бинарь, поднимает `kilo serve`, общается HTTP+SSE через `@kilocode/sdk`. Внутри — **Agent Manager** |
| JetBrains plugin | `packages/kilo-jetbrains/` | Клиент с тем же бэкендом |
| Kilo Desktop | `packages/kilo-console`/desktop | Отдельный клиент |

То есть архитектура — «сервер сессий + клиенты», как у opencode, а не расширение с собственным агентом. Agent Manager — панель-вкладка редактора: параллельные сессии в git-worktree, diff-панель против родительской ветки, отдельные терминалы, setup-скрипты и `.env`-копирование, импорт сессий из ветки/PR, «Continue in Worktree» (`docs/automate/agent-manager.md`).

**Командная поверхность.** В docs CLI — 44 строки слэш-команд (`/sessions`, `/new`, `/share`, `/timeline`, `/connect`, `/models`, `/variant`, …); `Tab` переключает primary-агентов, `Shift+Tab` — reasoning variant. Встроенные агенты: **code** (переименован из build), **plan**, **debug**, **ask**; **orchestrator** — `deprecated: true` (`kilocode/agent/index.ts:537-668`). Субагенты: `general` (полный доступ) и `explore` (read-only, bash только по allowlist).

**Kilo Swarm.** Общая доска для одной главной сессии и её `task`-потомков: `board_post` / `board_read`, панель Board в доке сессии, «Reset board», предупреждения о состоянии получателя. Доска **не** будит, не назначает и не останавливает агентов; каждая запись несёт «Stored only. This does not confirm delivery, reading, or action» (`docs/automate/agent-manager.md`, «Kilo Swarm communication»).

**Checkpoints.** `snapshot: true` (по умолчанию): отдельный git-репозиторий вне проекта, снапшоты на границах каждого вызова модели (step start/finish), revert — **на уровне сообщения пользователя**, не шага; `.gitignore` уважается; GC снапшотов — 7 дней; авто-очистка сессий — отдельная политика `retention` (по умолчанию off, 30 дней) (`docs/code-with-ai/features/checkpoints.md`).

### 2.2. Функциональность

**Маркетплейс (Kilo Marketplace).** Каталог `https://api.kilo.ai/api/marketplace`, кэш 300 с, 3 ретрая, таймаут 10 с, override `KILO_MARKETPLACE_BASE_URL` (`kilocode/marketplace/api.ts:12-15,36`). Четыре типа (`schema.ts:6`): `mcp`, `agent`, `skill`, `plugin`.
- Куда ставится: agent → `.kilo/agents/<name>.md` / `~/.config/kilo/agents/`; skill → `.kilo/skills/<name>/` / `~/.kilo/skills/`; MCP → `.kilo/kilo.json` / `~/.config/kilo/kilo.json`; plugin → `.kilo/opencode.json` + `.kilo/tui.json` (`docs/customize/marketplace.md`, «Files changed by installation»).
- Scope project/global, проект перекрывает global; диалог показывает назначение до записи; удаление — по scope.
- MCP может тащить **companion skills**; владение фиксируется receipt'ом `.kilo-marketplace.json`, удаление MCP удаляет и его скиллы (`marketplace/companions.ts`, `skill-archive.ts:8`).
- Безопасность архива скилла — сильная: `tar -tzPf`/`tar -tvzPf` **до** распаковки, запрет symlink/hardlink/спецфайлов, `..`, абсолютных путей, зарезервированных имён Windows, дублей путей, ровно один корневой каталог, запрет `.kilo-marketplace.json` внутри, YAML-парсинг без eval (защита от `---javascript`), `name` в `SKILL.md` обязан совпадать с id (`skill-archive.ts:44-133`).
- Чего нет: в схеме каталога **нет версии и хеша** (`MarketplaceItem` = id/name/description/category/author/…/content); целостность держится на HTTPS + структуре архива, не на digest.

**Агенты/режимы.** Кастомный агент — Markdown с YAML-frontmatter в `.kilo/agents/`, `.kilo/agent/`, legacy `.kilocode/agents/`, либо ключ `agent` в `kilo.jsonc`; имя = имя файла (вложенные папки → namespace `backend/sql`); поля: description, model, prompt, mode (`primary|subagent|all`), permission, color, steps, temperature/top_p, variant, hidden, disable. Organization-managed агенты приходят из облака, их нельзя удалить локально и они перекрывают встроенных с тем же именем. Legacy `custom_modes.yaml`/`.kilocodemodes` мигрируются (`modes-migrator.ts`).

**Права.** Три действия `allow`/`ask`/`deny`, glob-паттерны, **последнее совпадение выигрывает**; top-level `*` тоже участвует; MCP-инструменты — ключи `{server}_{tool}`; `.env` и `*.env.*` спрашивают по умолчанию (`.env.example` разрешён), `external_directory` — ask, `doom_loop` — ask; runtime-«щит» включает авто-approve без захода в настройки; проектный `kilo.jsonc` кэшируется до перезагрузки окна (`docs/getting-started/settings/auto-approving-actions.md`). Под-агент получает **свой** ruleset; от родителя наследуются только `deny`-правила и `external_directory` (`agent/subagent-permissions.ts:15-30`) — то есть ребёнок может быть шире родителя, если так написан.

**Rules/инструкции.** `instructions: [".kilo/rules/*.md"]` в `kilo.jsonc`, каталоги `.kilo/rules/` и `.kilocode/rules/`, глобальные `~/.kilo/rules` и `~/.kilocode/rules`, legacy `.kilocoderules`. В коде явно: «Only support .kilocoderules (no migration for .roorules or .clinerules)» (`rules-migrator.ts:6`) — совместимость с Cline/Roo по правилам **не заявляется**; `.cursorrules` в docs предлагается скопировать вручную.

**Субагенты.** `task` tool: foreground (ждёт результат) / background (`background: true`, результат приходит позже), `task_id` для продолжения упавшего ребёнка, вложенность по permissions и глубине; ребёнок неинтерактивен (не может спросить пользователя), делит каталог/worktree с родителем; `@agent-name` — ручной вызов. Agent Manager — отдельный слой для независимых сессий в worktree; `agent_manager` tool умеет `worktree|local|overview|prompt|stop|move|answer`, каждая capability требует отдельного одобрения.

**Провайдеры.** «500+ моделей», переключение на ходу, Kilo Gateway с нулевой наценкой, BYOK и кастомные провайдеры; отдельные модели для small/subagent/memory/compaction; reasoning variants (`README.md:28,39,133`; `docs/code-with-ai/agents/model-selection.md`).

**Телеметрия.** Продуктовая включена по умолчанию в CLI и Desktop; VS Code следует настройке редактора; выключение `KILO_TELEMETRY_LEVEL=off` или `experimental.openTelemetry: false`; в JetBrains — всегда включена (`docs/getting-started/settings/product-telemetry.md`).

**Workspace trust.** В VS Code всё, что опасно (browser automation, ссылки, часть фич), гейтится `vscode.workspace.isTrusted` (`kilo-vscode/src/extension.ts:81,217-239,323`); в CLI аналог — `external_directory`-правила и границы worktree.

### 2.3. Протокол действия

- Ядро — сервисы на Effect (`packages/opencode/src/`), сессия — durable сущность в SQLite; клиенты говорят с `kilo serve` по HTTP+SSE, SDK генерируется из HttpApi. Один бэкенд на хост расширения, переиспользуется сайдбаром, вкладками и Agent Manager.
- Ход: processor собирает system context из типизированных источников (`CONTEXT.md` — словарь: System Context, Context Source, Context Epoch, Admitted Prompt, Session Drain), компакция с эпохами, затем provider turn и исполнение инструментов; tool output ограничивается реестром, большой вывод уходит в managed-файл.
- Субагент — отдельная сессия, родитель получает результат; Agent Manager-сессия — отдельный worktree и терминал; Swarm — только записи на доске.
- Checkpoint-снапшоты снимаются до/после каждого шага модели; revert применяет состояние на границе сообщения.

### 2.4. Обработка ошибок

- `doom_loop` — отдельное право: при повторяющемся цикле падений Kilo спрашивает разрешение продолжить, а не молча крутится (`session/processor.ts:528`, `permission/index.ts`).
- Права: `ask` по умолчанию при отсутствии правила; deny-правила родителя наследуются ребёнком; `external_directory` — всегда ask, если не разрешено.
- Сессии: авто-очистка защищает активные сессии (busy или запись за последний час), сессии с недавним форком и под-агентов используемого чата; удаление необратимо.
- Снапшоты: отдельный GC раз в час, порог 7 дней; при неактивном проекте данные живут дольше.
- Плагины маркетплейса исполняются с полными правами — docs прямо предупреждают, что валидация маркетплейса не является security review.

---

## 3. Принадлежность фич слота

Заголовок слота: «Agent Teams, Arena, Goals, `/loop`, маркетплейс скиллов». Проверка по коду даёт **распределение не как в заголовке**:

| Фича слота | Где реально | Доказательство (путь/строка) |
|---|---|---|
| **Agent Teams** | **Qwen Code**, экспериментально | `packages/core/src/agents/team/TeamManager.ts:205` (2392 строки), `types.ts:180` `MAX_TEAMMATES = 10`, 9 team-инструментов в `packages/core/src/tools/`, `/coordinate` в `docs/users/features/multi-agent-coordination.md`. У Kilo аналога нет: `orchestrator` помечен `deprecated: true` (`kilocode/agent/index.ts:657`), делегирование — `task`-субагенты + Agent Manager, без общей доски задач и почты |
| **Arena** | **Qwen Code**, только там | `packages/core/src/agents/arena/ArenaManager.ts:101` (1920 строк), `types.ts:15` `ARENA_MAX_AGENTS = 5`, `/arena` в `packages/cli/src/ui/commands/arenaCommand.ts`. У Kilo сравнения моделей на одной задаче нет (Agent Manager — параллельные независимые сессии, не турнир) |
| **Goals** | **Qwen Code**, только там | `packages/core/src/goals/goal-runtime.ts` (1624), `goal-verifier.ts` (345), `goal-protocol.ts:27` no-progress 3, `:44` token budget 30M, `/goal` в `goalCommand.ts:92`. У Kilo цели нет — есть plan/debug-агенты и todo |
| **`/loop`** | **Qwen Code**, но это **cron-планировщик**, не «повтор до успеха» | `docs/users/features/scheduled-tasks.md:35-80`, bundled skill + `experimental.cron`, каналы — `ChannelBase.test.ts:11899+`. У Kilo аналога нет (есть `/timeline`, но не планировщик) |
| **Маркетплейс скиллов** | **Kilo Code** — полноценный (skill/agent/MCP/plugin); **Qwen Code** — только маркетплейс **расширений**, скиллы локальные | Kilo: `packages/opencode/src/kilocode/marketplace/` (12 файлов, 1953 строки), `schema.ts:6` 4 типа, `api.ts:12` api.kilo.ai. Qwen: `packages/cli/src/commands/extensions/sources.ts`, `extensionManager.ts:1838` Claude-формат; скиллы — `docs/users/features/skills.md` (каталоги, `/learn`) |
| Agent Manager (worktree-панель) | **Kilo Code** | `packages/kilo-vscode/src/agent-manager/`, `docs/automate/agent-manager.md` |
| Checkpoints/snapshots | **оба**, по-разному | Kilo: `kilocode/snapshot/` (1794 строки), revert по сообщению; Qwen: `/restore` — откат файлов к checkpoint перед tool call (`docs/users/features/commands.md`) |
| Субагенты | **оба** | Qwen: `agents/runtime/subagent-executor.ts`, `fork`/`fork_turns`/`fork_tools`; Kilo: `task` tool + `general`/`explore` |
| Plan-режим | **оба** | Qwen: 5 approval modes, `enterPlanMode`/`exitPlanMode`; Kilo: агент `plan`, право писать только plan-файлы (`plan-file.ts:50`) |
| Rules/инструкции проекта | **оба** | Qwen: `.qwen/QWEN.md` + memory; Kilo: `instructions`, `.kilo/rules/*.md`, `.kilocoderules` |

**Вывод для слота:** 4 из 5 фич заголовка (Agent Teams, Arena, Goals, `/loop`) — это Qwen Code; маркетплейс скиллов в полном виде — Kilo Code (у Qwen только расширения). Kilo при этом даёт лучший материал по режимам/правам/субагентам, Qwen — по мультиагентности и целеполаганию.

---

## 4. Аудит лишнего

Что Sqwidix тащит, а эти два конкурента обходятся без этого. Сравнение по нашему коду на `2f3ccc2`.

### 4.1. `skills_marketplace.py` против их маркетплейсов — не дублируем ли?

Наш модуль — 308 строк: один HTTPS-индекс, поиск по токенам, установка одного `SKILL.md`, `skills-index.json`, 5 целей (`harness`, `claude`, `codex`, `antigravity`, `hermes`), обязательный `sha256` из индекса, `https`-only, резолв публичного IP, запрет cross-origin, лимиты 2 MiB/512 KiB (`harness/src/harness/skills_marketplace.py:24-27,104-149,229-237`).

| Аспект | Sqwidix | Kilo | Qwen |
|---|---|---|---|
| Типы | только skill | skill + agent + MCP + plugin | extension (плагин) |
| Каталог | один JSON-индекс по URL | api.kilo.ai, 4 типа, companion skills | sources (Claude-формат), git/архив |
| Целостность | **обязательный sha256**, https-only, pin IP | HTTPS + строгая tar-валидация, **без хеша/версии** в схеме | HTTPS/git, конвертеры, без единого digest |
| Версии | нет (переустановка поверх) | нет в схеме каталога | multi-version установка расширений |
| Куда ставит | 5 чужих харнессов + свой кэш | project/global в свои каталоги | свои каталоги расширений |

**Не дублируем по существу:** наш маркетплейс уже и строже по целостности, но не умеет multi-file скиллы, scope project/global, companion-скиллы и версии. Дублирование — только в слове «маркетплейс».

**Лишнее у нас:** цели `claude/codex/antigravity/hermes` — запись в каталоги **чужих продуктов** (`~/.claude/skills`, `~/.codex/skills`, `~/.gemini/antigravity/skills`, `~/.hermes/skills`). Ни Kilo, ни Qwen так не делают. Это осознанная кросс-харнесс-фича, но она расширяет поверхность записи за пределы нашего workspace и требует отдельного решения владельца: оставить как opt-in или убрать в 0.1.4.0.

**Мелочь:** поле `visibility` в индексе читается и сохраняется, но нигде не фильтрует выдачу — мёртвый атрибут.

### 4.2. `children.py`, `arbiter.py`, `distributed/`

- **`children.py` (312 строк)** — аналог есть у обоих: Qwen teams/subagents, Kilo `task`. Наш отличается строгим пересечением прав (`child_rights`: пересечение роли и прав родителя, `children.py:20-25`), запретом `spawn` у детей, общим бюджетом дерева и строгим минимумом лимитов (`_parse_child_limits`). Не лишнее.
- **`arbiter.py` / JEV** — аналог у Qwen один: режим **Auto** (LLM-классификатор решает, что безопасно). У Kilo аналога нет — только статические allow/ask/deny. Наш JEV — внешний мост, журнал `jev.log`, пороги 0.4/0.6, серия «почти-нет»; это дифференциатор, не лишнее.
- **`distributed/` (14 модулей: registry, leases, placer, executor, pull, worktree, scaling, store)** — аналогов нет ни у кого. Qwen managed-agent-server и Kilo cloud sessions — это серверные сессии, но без реестра узлов, lease, планировщика по метрикам и pull-транспорта. Это **самая крупная наша подсистема без конкурентного аналога**. Вопрос владельцу: держать её в OSS-ядре или вынести в internal, как панель. В рамках аудита фиксирую как кандидат на «не тащить дальше без пользователя».

### 4.3. Состав CLI-команд

У нас 23 top-level команды (`shots/ours-help.txt`): `review, cycle, diagnostics, desktop-workspace, run, chat, surfaces, sync, sessions, handoff, sidecar, server, self-install, parity, desktop-resources, execution-policy, plan, doctor, init, status, cancel, skills, code-search`.

Пользовательских по смыслу — 10 (`run`, `chat`, `init`, `status`, `review`, `cancel`, `sessions`, `handoff`, `skills`, `plan`); остальные 13 — инфраструктура/диагностика/проверки. У Qwen — 85 слэш-имён и большой CLI; у Kilo — 44 слэш-строки и CLI-подкоманды. По числу мы **не раздуты**; проблема в другом: внутренние команды видны в `--help` наравне с пользовательскими и создают впечатление «комбайна». Дешёвое улучшение — скрыть/сгруппировать (предложение S137-27).

### 4.4. `ideas.py` — есть ли аналог?

Наш `ideas.py` (72 строки) — read-only `IdeaPipeline` с `IdeaCard` и обязательным owner-gate (`begin_implementation` падает без выбранной карточки). **В `harness/src` он нигде не используется — только `harness/tests/test_ideas.py`.** Это мёртвый код.

Аналог у Qwen — `/goal-draft` + `propose_goal`: read-only скилл пишет цель по шаблону, модель предлагает её через диалог одобрения, без одобрения ничего не запускается. У Kilo — plan-агент. То есть идея «read-only исследование → карточка → выбор владельца» живая и полезная, но у нас не подключена. Либо подключить `ideas.py` как goal-draft (S137-04), либо удалить в 0.1.4.0.

`findings.py` (333 строки) — не аналог Goals: это конверт структурированных находок ревьюера, дедуп и безопасный steer. Используется (`reviewer.py:94`, `sidecar.py:947`). Аналоги есть у обоих (Qwen `/review`, Kilo `review`), но наш формат с `verified_location` и запретом fix-steer без проверенной локации — сильнее.

### 4.5. Что ещё мы тащим без конкурентного аналога

- `self_install` (установка воркера по SSH с отпечатком host-ключа), `sync` (upload/download/diff/apply/rollback), `parity` (каталог действий + один прогон), `sidecar`, `desktop_workspace`, `execution_policy`, `cycle`-ledger, `handoff`-квитанции. Это не «лишнее» в смысле «бесполезное», но это наша инфраструктурная надстройка, которой у конкурентов нет вообще — они решают те же задачи сервером/IDE. В 0.1.4.0 стоит проверить, какие из них реально используются снаружи, и не тащить остальные в публичный `--help`.

---

## 5. У нас лучше

С доказательством из нашего кода/документов.

1. **Целостность установки скиллов.** У нас `sha256` обязателен и сверяется, иначе установка падает; только `https`; резолв публичного IP; cross-origin редиректы запрещены; жёсткие лимиты размера (`skills_marketplace.py:104-112,137-149,231-237`). У Kilo в схеме каталога нет ни версии, ни хеша; у Qwen расширения ставятся из git/архивов с конвертерами. Наш подход — единственный из трёх с пиннингом содержимого.

2. **Жёсткий пол безопасности, независимый от режима.** `guard_reason` = опасное действие **или** секрет, и `needs_confirmation` спрашивает его даже в `ultra`/`never`; неизвестный режим — fail-closed (`safety.py:133-177`). У Qwen YOLO авто-одобряет всё, включая shell; у Kilo широкое `allow`-правило снимает подтверждения почти со всего (дефолтные исключения — `.env`, `external_directory`, `doom_loop`, но и они перекрываются правилами). Наш инвариант «режим не отменяет безопасность» записан в контракте и в коде.

3. **Права детей — только пересечение.** `child_rights` возвращает пересечение роли и прав родителя, `spawn`/`wait_children`/`ask_user` у ребёнка отбираются (`children.py:20-25`), `max_depth` по умолчанию 3, `max_children` — предохранитель. У Kilo под-агент получает **свой** ruleset, а от родителя наследуются только deny и `external_directory` (`subagent-permissions.ts:15-30`) — ребёнок может быть шире родителя. У Qwen тиммейт тоже конфигурируется своей ролью/режимом.

4. **Бюджеты до вызова и fail-closed на мусорных лимитах.** `limits.decide` возвращает `deny/cheaper/later` **до** запроса к модели; `nan`/`inf`/`bool` не отключают лимит, а дают `invalid_limit` (`limits.py:169-220`, контракт §8). У Qwen Goals по умолчанию 30M токенов и отдельные turn/time-бюджеты; у Kilo — `steps` на агента. Наш набор (шаги/время/деньги/секунды/циклы + жёсткий `hard_usd`) и правило «что кончилось первым — то и останавливает» — полнее, и при этом A20-совместим: в промптах нет лимитов по токенам.

5. **Защита от split-brain и квитанция терминального состояния.** `cycle.py` держит один `active.lock` на `folder_token`, lock-файлы никогда не удаляются (защита от flock inode race), ledger — at-least-once; `handoff` пишет квитанцию и после `SIGKILL` сохраняет `died/unknown`, а не прошлый статус (README, «handoff»). У конкурентов сессия живёт в сервере/SQLite, но квитанции терминального состояния и защиты одного workspace от двух циклов нет.

6. **Откат файлов точнее.** У нас `snapshot.py` + `rollback.py` — трёхсторонний diff и conflict-safe откат (`rollback.py:1` SAF-03), статусы `safe/unsafe/ignored`. У Kilo revert — на уровне сообщения (все шаги хода откатываются вместе), у Qwen `/restore` — к checkpoint перед tool call.

7. **Контракт поверхностей.** `surfaces.py` проверяет инварианты: ровно одна primary-пара CLI/TUI, web — только тонкий optional, панель — internal и **не в OSS**; `assert_no_panel_in_oss_paths` запрещает приватные пути в OSS-дереве (`surfaces.py:127-226`). У Qwen и Kilo поверхности растут свободно (desktop, web, mobile, каналы, IDE) — инварианта нет.

8. **Команды с trust-хешем и без inline shell.** `.harness/commands/*.md` загружаются с containment, опциональным sha256-trust, `max_permission` и запретом `shell`/inline-команд (`commands.py:43-89`). У Qwen кастомные команды — Markdown/TOML без хешей; у Kilo — `instructions` без trust-модели.

9. **Детерминированный plan ingest.** `plan_ingest.py` разлагает plan-доки в backlog: чистая функция, digest, идемпотентная запись, owner-gate для крупных задач (`plan_ingest.py:1-30`). Аналога нет ни у кого — у них plan-режим интерактивный, а не пакетный.

10. **Нет телеметрии.** У Kilo продуктовая телеметрия включена по умолчанию (CLI/Desktop), в JetBrains всегда; у Qwen — usage statistics по умолчанию. У нас телеметрии нет вовсе; единственный исходящий канал — `[notify]` Telegram по желанию.

---

## 6. Ограничения этого аудита

- Живых прогонов не было (правило слота): поведение восстановлено по коду, тестам и официальным docs. Где docs расходятся с кодом — приоритет у кода, расхождение отмечено.
- TUI-скриншоты конкурентов не снимались; интерфейс описан по docs и именам команд.
- Kilo — движущийся форк OpenCode: архитектура «CLI + клиенты» может измениться; зафиксирован commit `648e1936`.
- Числа (85 команд, 106 файлов инструментов, 44 слэш-строки, 500+ моделей) — машинные счётчики из `shots/*-feature-index.txt`; «500+ моделей» — заявление README, не проверено по каталогу.
