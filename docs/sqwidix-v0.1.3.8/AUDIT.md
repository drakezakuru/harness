# Аудит 0.1.3.8 — DeepSeek Harness (`dsh`) и Hermes

Слот `0.1.3.8` серии исследований харнессов (`docs/sqwidix-v0.1.4.0/PLAN.md`, строка реестра
`0.1.3.8`). База разбора — `2f3ccc2` (v0.1.3-work). Фокус слота: всё-плагинная архитектура,
Cordis, web-UI; для Hermes — исторический референс v0.1.1.

## Шапка источников

| | DeepSeek Harness (`dsh`) | Hermes |
|---|---|---|
| Репозиторий | `https://github.com/deepseek-ai/deepseek-harness` | `NousResearch/hermes-agent` (локальная reverse-копия) |
| Лицензия | MIT, Copyright (c) 2026 DeepSeek (`LICENSE`) | MIT, Copyright (c) 2025 Nous Research (`repo/LICENSE`) |
| Commit | `741a7ae1a55f760398cf93ae3fd9dbd97cb07e90` (2026-12-11, merge PR #10340 «release dsh-0.3.0-alpha.1») | README копии закрепляет `f301e86` (2026-11-02); фактический HEAD `repo/` — `e385ca1e7f2f013197f23c7e7bae3e724df7e4b6` (2026-11-09) |
| Дата разбора | 2026-12-11 | 2026-12-11 |
| Метод | `git clone --depth 1` в `/home/deck/.cache/harness-research-2026-12/deepseek-harness`; чтение README/docs/исходников. Код не запускался, `pnpm install` не выполнялся | чтение `hermes-reverse/*.md` + точечная сверка с `repo/`. Код не запускался, копия не изменялась |
| Объём | 329 МБ, 26 051 файл; 62 пакета в `packages/`, 87 пакетов в `packages/client` (68 из них `ui-*`), 30 групп инструментов в каталоге, 8 395 `.ts/.tsx`, 312 880 строк | sparse-checkout 94 МБ, 2 595 `.py`; полный репозиторий ~1.39 ГБ |
| Материалы | `shots/dsh-*` | `shots/hermes-*` |

Оговорки к источнику Hermes: reverse-копия описывает коммит `f301e86`, но `repo/.git` содержит
более поздний HEAD `e385ca1` (2026-11-09), а объекта `f301e86` в локальном клоне нет. Все
цитаты ниже — по документам копии (они привязаны к `f301e86`) и по фактическому содержимому
`repo/` там, где это проверялось. Расхождение зафиксировано в `REMAINING.md` (B1).

---

# 1. DeepSeek Harness (`dsh`)

## 1.1. Интерфейс

**CLI — единственный лаунчер приложений.** `dsh` — «sole supported Node application launcher»;
всё остальное — профили (`apps/cli/README.md:7`). Режимы:

| Команда | Что делает |
|---|---|
| `dsh web` / `dsh --profile web` | Web UI на `http://127.0.0.1:3080`, печатает URL с процессным токеном, открывает браузер |
| `dsh --profile headless "job"` | одна свежая persisted-сессия, печатает финальный ответ, выходит |
| `dsh --profile sdk` / `sdk-preset` / `sdk-minimal` | JSON-RPC stdio для SDK |
| `dsh --profile acp` | ACP stdio для редакторов (Zed/VS Code/JetBrains) |
| `dsh plugin --profile <name> <pnpm args>` | управление плагинами профиля через pnpm |
| `--dump-config`, `--dump-default-config`, `--dump-config-schema` | посмотреть собранное дерево без загрузки |

**TUI в поставке нет.** В README упоминается только пример `dsh --profile tui --resume <id>` с
пометкой «assuming the tui profile is installed» (`apps/cli/README.md:29`). Это принципиальное
отличие от нас: dsh — **web-first**, а не CLI/TUI-first.

**Web UI — основной интерфейс.** Экраны и состояния (по `packages/bundle/web-app/README.md`
и `docs/user/guide/*`):

- **чат-сессия** с деревом сессий, вложениями, стримингом ответа и tool-карточками;
- **Workspaces**: до выбора рабочей папки композер недоступен (`docs/user/guide/index.md`);
- **Settings → Models / Providers**: ключ DeepSeek API, кастомные OpenAI-совместимые
  эндпоинты, каталог моделей (`docs/user/guide/providers.md`);
- **Plugins**: вкладки Installed / Discover (маркетплейс индексов), включение/выключение
  строк, установка/удаление бандлов, версии и совместимость (`docs/user/guide/plugin-market.md`);
- **Automation tasks**: глобальная страница расписаний (cron-аналог) + часы в заголовке сессии
  (`docs/user/guide/schedule.md`);
- **Agent presets** (standard / cordis / ptc / creator / minimal / chat) и **Agent Teams** с общей
  доской задач (`packages/bundle/web-app/README.md`);
- **Remote connection**: вход по токену, pairing второго браузера по коду, cookie `Secure`
  при HTTPS, Host/Origin fence, `--public-url` для reverse proxy.

**Безопасность входа.** Стартовый URL содержит процессный токен; браузер обменивает его на
подписанную cookie и редиректится на URL без токена. Второй браузер запрашивает доступ, код
подтверждается в Settings → Remote connection. Порт по умолчанию 3080; `--tls-cert`/`--tls-key`
включают HTTPS без fallback на HTTP; wildcard-адреса запрещены.

**Desktop.** Отдельное Electron-приложение (`apps/desktop/README.md`) несёт тот же рантайм и
Web-приложение, профиль `desktop` зарезервирован. Это не TUI и не отдельный агент.

**Что доступно headless.** `headless`-профиль: одна сессия, финальный ответ в stdout, без
сервера. `sdk`/`acp` — машинные поверхности. То есть у dsh headless-путь есть, но он вторичен
относительно Web UI.

## 1.2. Функциональность

**Инструменты.** 30 групп инструментов в каталоге (`docs/tool-catalog.md`, 91 упоминание `dsh-tool-*`): bash/pwsh (обычный и persistent PTY), fs (read/write/edit),
fs-search, str-replace-editor, web (search/fetch), browser-use (Stagehand), computer-use,
MCP (client + manager + resources), skill, todo, plan, goal, jobs, deliverables, document
(Office), ask-user, session-control, subagent/subagent-fork, agent-team, plugin-manager,
plugin-market, cordis (runtime introspection). Каталог: `docs/tool-catalog.md` (91 упоминание
`dsh-tool-*`). Схемы — единый JSON-value DSL (`docs/subsystems/tools.md:183`).

**Режимы/пресеты.** Агентские пресеты (standard, cordis, ptc, creator, minimal, chat) задают набор
инструментов, персону и поведение компакции на сессию. PTC — programmatic tool calling:
модель пишет программу (sandboxed Node), которая вызывает инструменты через bindings. Agent Teams добавляет task board и
политику задач поверх обычных субагентов.

**Approvals.** Отдельный seam `ctx.approval` (`docs/subsystems/approval.md`): закрытый набор
исходов `allowed-once | rejected | cancelled | unavailable`, политика на сессию `ask | never`,
fail-closed по умолчанию (`unavailable` = отказ). Каждый ask/decide пишется в журнал сессии
(`approval/asked` + `approval/decided`), но не в транскрипт модели.

**Sandbox.** Три режима только для файловых эффектов: `read-only`, `workspace-write`,
`danger-full-access` (`docs/subsystems/sandbox.md`). Бэкенды: Linux bwrap/Landlock, macOS
Seatbelt, Windows ACL restricted token; enforcement честно репортится как `full | partial`.
Сеть и видимость процессов вне этой модели. Bash/PTY/LSP ходят через общий `ctx.subprocess`,
поэтому sandbox переключает их все сразу.

**Память.** Встроенной долговременной памяти нет. Память подключается **MCP-серверами**
(Memorix, MCP Reference Memory, Engram) как default-off примеры (`docs/user/guide/mcp-memory.md`).
Контекст сессии — append-only session log + компакция.

**Субагенты.** `ctx.agents` + subagent providers (свежий ребёнок или делегированный turn в
другом продукте), Agent Teams для общей доски задач. Дерево активаций принадлежит runtime.

**Cron-аналог.** Полноценный: Host Schedule, RFC 5545 recurrence, IANA-зоны, четыре инструмента
`schedule_create/list/view/edit`, страница Automation tasks, доставка в существующую сессию,
в одну новую или в новую на каждый запуск, записи доставок с retention
(`docs/user/guide/schedule.md`, `packages/schedule/`).

**Скиллы.** `ctx.skills` — реестр провайдеров (локальные, упакованные, удалённые), слоистый
host+scope, прогрессивный каталог и инструмент `skill` (`docs/subsystems/skills.md`).

**MCP.** stdio и Streamable HTTP, инструменты `mcp__<server>__<tool>`, ресурсы и инструкции
сервера в системный промпт, менеджер серверов с restart/probe (`docs/subsystems/mcp.md`).

**Плагин-маркет.** JSON-индекс (до 128 МиБ), Discover-вкладка, установка версии с проверкой
совместимости; индексы — третья сторона, DSH проверяет формат, но не заявления
(`docs/user/guide/plugin-market.md`).

**Чего нет.** Нет встроенной долговременной памяти, нет TUI в поставке, нет «одного бинаря с
двумя режимами» как у нас — есть профили.

## 1.3. Протокол действия

**Это не JSON-действие, а нативные tool calls.** Модель отвечает tool-call'ами провайдера;
адаптер `ctx.llm` нормализует поток. Шаг (step) — один запрос модели плюс вызванные
инструменты; turn — ноль или больше шагов (`docs/architecture.md:85`).

Порядок turn'а (`docs/architecture.md:89-112`):

```
turn/start → claim input + queued message → snapshot model → agent/pre-step
→ step/start → agent/request → prepareCall → commit system/user messages
→ derive history from log → stream → agent/assistant-stream
→ tool/call* → tools/pre-execute → tools/execute → tools/post-execute → tool/result*
→ step/end → (tools owe another request) → next step
→ agent/turn-stopping → turn/end
```

Ключевые свойства:

- **waterfall-события** (`agent/pre-step`, `agent/request`, `llm/stream`, `tools/pre-execute`,
  `tools/execute`, `tools/post-execute`) — слушатель обязан вызвать `next()`, иначе
  короткое замыкание; это вокруг-middleware, а не наблюдатели;
- **режимы исполнения инструментов** `parallel | exclusive`: exclusive образует барьер
  порядка, parallel может пересекаться (`docs/subsystems/tools.md:363+`);
- **модель-видимое = залогированное**: каждый запрос реконструируется из session log,
  `deriveMessages()` проецирует историю; неудачные попытки живут как `assistant/attempt`
  без добавления в историю модели (`docs/architecture.md:132`);
- **лимиты**: retry-политика на маршрут, компакция по порогу, но **нет пользовательского
  бюджета шагов/времени** как у нас: turn закрывается, когда «ничего не должно».
  Ограничение — размер контекста (компакция) и политика провайдера.

**Финал.** Отдельного действия `finish` нет: turn заканчивается, когда модель вернула
текстовый ответ без tool calls и очередь шагов пуста. Для headless печатается финальный ответ.

**A20.** dsh не навязывает лимит токенов в промптах, но его компакция и retry-политика
завязаны на токены/контекст. Наш A20 запрещает лимиты по токенам в промптах и проверках;
из dsh можно брать только организационные идеи (retry, классификация пустого ответа), не
бюджеты.

## 1.4. Архитектура/плагины и Cordis

**Тезис.** «Every part of the product is a plugin, including the model adapter, the tool
registry, the session log, and the agent loop itself, so each is replaceable from
configuration. There is no privileged core to patch» (`docs/architecture.md:9`).

**Cordis — это вендоренный plugin-фреймворк под dsh**, не протокол и не подсистема продукта
(`docs/cordis-primer.md`, `vendor/README.md`). Пять идей:

1. **плагин** — объект/функция с `apply(ctx)` (или `Service`-подкласс);
2. **контекст** — репозиторий сервисов; сервис занимает стабильный ключ `ctx.tools`,
   `ctx.llm`, `ctx.sessions`, `ctx.approval`, `ctx.schedule`, `ctx.skills`, `ctx.mcpManager`;
3. **`inject`** — декларация зависимостей; порядок загрузки выражен требованиями, а не
   ручной последовательностью;
4. **типизированные события** — `emit | waterfall | parallel | serial | bail`;
5. **регистрации — обратимые эффекты** (`ctx.effect()`, `ctx.on()`): выгрузка плагина
   разматывает промпт-секции, схемы инструментов, адаптеры и слушателей.

**Что именно является плагином.** Всё: модель-адаптер (`ctx.llm`), реестр инструментов
(`ctx.tools`), журнал сессий (`ctx.sessions`), агентский цикл (`ctx.agentLoop`), approval,
sandbox, компакция, web-сервер, клиентские UI-модули, даже страницы настроек. Клиентская
часть — тоже плагины: 87 пакетов в `packages/client` (68 из них `ui-*`), регистрирующих узлы
чата и рендереры.

**Как грузится.** Профиль — именованная композиция в Harness home: список бандлов +
`cordis.patch.yml` пользователя + home-patch + `--patch`-оверлеи. Бандл — формат дистрибуции
строк конфигурации и кода; слои применяются к пустому списку: бандлы по порядку, затем
профильный патч, home-патч, оверлеи. Патч адресует строку по `id` и заменяет её конфиг
целиком либо вставляет новую. `dsh --profile web --dump-config` печатает дерево.

**Версии/совместимость.** Установка и старт проверяют `engines.dsh` (или peer-диапазоны DSH)
против текущей версии; несовместимый плагин требует явного exact-version exemption
(`apps/cli/README.md:47`, `packages/boot/plugin-manager/README.md`). Есть `version-exemptions`,
`allow-version`, `revoke-version`; обновления сверяют версии и откатываются при
`unexpected-package`/`not-bundle`.

**Изоляция плагинов — её нет.** Host-код плагина исполняется **in-process, вне workspace
sandbox** (`packages/boot/plugin-manager/README.md:31`). Плагин-менеджер требует
`danger-full-access` или approval на каждое действие; установка/удаление идут через pnpm;
build-скрипты требуют отдельного approval. Но после загрузки плагин — это доверенный код в
процессе хоста с доступом к файлам, сети и сервисам. Это главный архитектурный риск dsh и
главное отличие от нашей модели (MCP stdio + hooks + команды с sha256).

**HMR.** `dsh-hmr` следит за профилем, патчами и оверлеями и пересобирает дерево одним
сериализованным reload'ом; без HMR изменения применяются после рестарта, кроме сохранения
Config Editor. HMR выключен в headless/sdk/acp.

**Точки расширения (таблица «куда добавлять поведение», `docs/architecture.md:154-176`).**
Провайдер модели → `ctx.llm`; инструмент → `ctx.tools`; shell → `ctx.shell`; терминал →
`ctx.terminals`; человеческая команда → `ctx.commands`; фоновые jobs → `ctx.jobs`; webhook →
`ctx.webhookRuntime`; файловая политика → `ctx.fs`; sandbox → `ctx.sandbox`; перехват
запроса/инструмента → `agent/*`/`tools/*`; UI → `ctx.agents` + `session/event`.

## 1.5. Обработка ошибок

- **Пустой ответ — retryable ошибка, не успех.** Оба адаптера превращают терминальный `stop`
  без content-блоков в `finish {kind:'error'}` с кодом `EMPTY_RESPONSE`, и `dsh-llm-retry`
  ретраит его по умолчанию (`docs/subsystems/llm-streaming.md:308`).
- **Retry-политика на маршрут.** `normal` (finite `maxRetries`, `retryableCodes`,
  `initialDelayMs`, `maxDelayMs`, `jitterRatio`) или `always`; по умолчанию **5 ретраев**.
  Политика захватывается при регистрации маршрута и не меняется при disposal
  (`docs/subsystems/llm-streaming.md:312-320`).
- **Один вызов адаптера = одна попытка провайдера.** Библиотечные ретраи выключены; recovery —
  на уровне агента, через `agent/request-error` (waterfall): слушатель может вернуть
  `{kind:'retry'}` после починки, иначе ошибка терминальна (`docs/subsystems/core.md:398`).
- **Отмена.** Каждый вызов несёт `AbortSignal`; отмена во время `prepareCall` не коммитит ни
  system-, ни user-сообщения. Прерванный поток сохраняется как `assistant/attempt`, не как
  сообщение модели.
- **Падение инструмента.** Неудачный шаг записывает отсутствующие tool results; tool-ошибки
  идут как обычный результат с `isError`, а не роняют turn.
- **Компакция под локом.** `compaction/start` → summary → `compaction/end`; crash посередине
  оставляет orphaned lock, который детектируется, а не выдаёт себя за успех. Есть
  `image/offload` для картинок.
- **Границы.** `danger-full-access` не вызывает `ctx.sandbox`; enforcement `partial`
  репортится честно, и потребитель, которому нужна абсолютная граница, обязан отказать.

---

# 2. Hermes (локальная reverse-копия)

## 2.1. Интерфейс

Один `AIAgent` обслуживает много поверхностей (`ARCHITECTURE.md:7`): CLI (Python REPL,
one-shot `-z`, `--format stream-json`), Ink TUI (`ui-tui`, React 19 + форк Ink), gateway
(Telegram/Discord/Slack/WhatsApp/Signal/Email), HTTP API (OpenAI Chat Completions, Responses,
`/v1/runs`), ACP stdio, cron, batch, library.

- **CLI:** `hermes` → `hermes_cli/main.py`; ~60 subcommand'ов; без subcommand — `chat`.
  Exit codes: 0 успех, 1 ошибка, 2 usage, 130 interrupt. `-z/--oneshot` — только финальный
  текст, approvals обходятся; `--format stream-json` — JSONL `system/init → text/tool_use/
  tool_result → result` (`CLI_CONFIG_PLUGINS_CRON.md:54-60`).
- **TUI:** тонкий клиент; Python владеет сессиями, инструментами, моделью. Транспорт —
  newline-delimited JSON-RPC по stdio или аутентифицированный WebSocket. Кадры несут
  `turn_id`, `segment`, `offset` в UTF-16 code units, поэтому reconnect/replay делает upsert,
  а не дубли (`CLI_CONFIG_PLUGINS_CRON.md:170-180`).
- **Gateway:** один процесс на профиль, single-instance двумя фазами (flock + `O_EXCL` PID),
  control socket фатален; busy-политики `interrupt | queue | steer`; FIFO admission на
  разговор (`GATEWAY.md`).
- **HTTP API:** отказывается стартовать без API-ключа ≥16 символов; OpenAI-совместимые
  `/v1/chat/completions` и `/v1/responses`; `/v1/runs` — async control plane с SSE,
  approvals/clarify/steer/stop (`GATEWAY.md:236-286`).
- **Web-UI у Hermes нет.** Свежий upstream README описывает CLI, TUI, gateway и Hermes
  Desktop, но не браузерный web-UI (проверено WebFetch 2026-12-11). Это важное отличие от
  dsh: Hermes — terminal/gateway-first.
- **Slash-команды:** единый `COMMAND_REGISTRY` (`CommandDef`: name/description/category/
  aliases/args_hint/subcommands/cli_only/gateway_only/busy_policy/…), из которого выводятся
  CLI help, gateway dispatch, Telegram `BotCommands`, Slack mapping и autocomplete
  (`CLI_CONFIG_PLUGINS_CRON.md:32-52`).

## 2.2. Функциональность

- **Инструменты:** registry с self-registration при импорте, AST-discovery с кэшем по
  `(mtime_ns, size)`, `check_fn`-гейтинг с TTL 30 с и «last good» 60 с, toolsets с
  `includes`-рекурсией, `disabled_toolsets` вычитаются последними, кросс-toolset shadowing
  запрещён без `override=True` (`TOOLS.md:7-47`).
- **Terminal backends:** local/docker/ssh/modal/daytona/vercel; foreground timeout 600 с
  повышается до tracked background; timeout → kill, `exit_code=124`; process registry —
  rolling buffer 200K, max 64 процессов, TTL 1800 с, idle reaper 60 с (`TOOLS.md:99-136`).
- **Файлы:** чтение с 9 guard'ами (NT/device, FIFO/socket, internal denylist, документы,
  binary, negative cache, dedup, реальное чтение); запись с fail-closed JSON/YAML/TOML
  syntax gate, atomic stdin, SHA-256, lint/LSP; hard-denied SSH keys, cloud credentials,
  `.env*`, state.db (`TOOLS.md:138-181`).
- **Approvals:** floors (hardline `rm -rf /`, `mkfs`, fork bomb, `kill -1`, shutdown/reboot)
  **до** любых bypass; режимы `manual | smart | off`; `smart` — guardian LLM с
  APPROVE/DENY/ESCALATE; YOLO отдельно; human wait блоками по ~1 с до 300 с; «silence is
  not consent»; `once/session/always` (`TOOLS.md:183-222`).
- **Делегирование:** `delegate_task`, дети в daemon thread pool, fresh conversation,
  `skip_memory`, `skip_context_files`, наследуют toolsets родителя, но не получают
  инструментов, которых у родителя нет; теряют `delegate_task`, `clarify`, `memory`,
  `send_message`, `cronjob_manage`, `kanban`; `max_spawn_depth` default 1, concurrency 10,
  one-shot total 2 (`TOOLS.md:224-241`).
- **MCP:** stdio/Streamable HTTP/SSE, `mcp__<server>__<tool>` (clamp 64 символа), trust
  `full` по умолчанию, `trust: untrusted` требует human approval для non-`readOnlyHint`;
  recovery ladder: trust gate → circuit breaker → OAuth refresh → reconnect → respawn
  (`TOOLS.md:257-263`).
- **Память:** встроенные `MEMORY.md` (среда/заметки) и `USER.md` (профиль пользователя) в
  `$HERMES_HOME/memories`, записи через `\n§\n`, бюджеты 2200/1375 символов, file lock +
  re-read + atomic rename, threat scan, frozen prompt snapshot; ровно один внешний
  `MemoryProvider`, egress-redaction всегда (`STATE_AND_MEMORY.md:136-173`).
- **Скиллы:** `SKILL.md` + YAML frontmatter, progressive disclosure (в промпте только
  `name: description`), `skills_list` / `skill_view`, `skill_manage` (create/edit/patch/
  delete), hub install через quarantine → scan → provenance lock (`STATE_AND_MEMORY.md:175-216`).
- **Cron:** `$HERMES_HOME/cron/jobs.json`, `parse_schedule` (natural phrases, `every 30m`,
  5–6-полевой cron, ISO, `in 30m`), tick каждые 60 с, `next_run_at` сдвигается под локом
  **до** запуска (at-most-once), one-shot `run_claim`, catch_up, ledger статусов, delivery
  `local|origin|platform:chat|all|bot-chat` (`CLI_CONFIG_PLUGINS_CRON.md:228-298`).
- **Плагины:** bundled → user → project (opt-in) → pip entry points; `plugin.yaml`/`json`
  v2; kinds `standalone|backend|exclusive|platform|model-provider`; gate: disabled wins,
  enabled allow-list, bundled backend сразу, platform отложенно; `PluginContext` даёт
  `register_tool`, `register_cli_command`, `register_command`, `register_context_engine`,
  `register_memory_provider`, `register_platform`, `register_hook`; capabilities
  (`tools.override`, `llm.*_override`, `gateway.platform_actions`) — consent-gated, неизвестные
  id отбрасываются fail-closed (`CLI_CONFIG_PLUGINS_CRON.md:182-226`).
- **Gateway authz:** default deny, 10-шаговая цепочка (local → webhook/trusted_inbound →
  relay/allowlists → allow-all → role → pairing → env → own-policy → `GATEWAY_ALLOW_ALL_USERS`
  → deny); pairing-коды 6 символов, salted SHA-256, constant-time, TTL, lockout.
- **Delivery ledger:** at-least-once доставка финалов, `pending/attempting/delivered/failed`,
  восстановленные ответы помечаются `♻️ Recovered reply` (`GATEWAY.md:195-213`).

## 2.3. Протокол действия

**Нативные tool calls в трёх проводах, один внутренний формат.** Chat Completions, Anthropic
Messages и Codex Responses нормализуются в `NormalizedResponse`/`ToolCall`; цикл не знает,
какой провод использовался (`AGENT_LOOP.md:44-60`).

Условие цикла (`AGENT_LOOP.md:13-17`):

```python
while _prelude_action != "break" and (
    (s.api_call_count < agent.max_iterations and agent.iteration_budget.remaining > 0)
    or agent._budget_grace_call
):
```

- `max_iterations` — жёсткий предел числа API-вызовов;
- `iteration_budget` — отдельный бюджет, который тратят и инструменты;
- `_budget_grace_call` — один дополнительный вызов для корректной финализации.

Одна итерация: `begin_iteration` (interrupt, review-input budget, `api_call_count += 1`) →
`prepare_iteration` (drain `/steer`, ремонт tool-аргументов, role alternation) →
`assemble_api_request` (сообщения, схемы, prompt-cache markers) → preflight (компрессия) →
`_run_api_retry_loop` → `normalize_model_response` → tool round или финальный текст.

**Инвариант persist-before-execute:** assistant-row с `tool_calls` пишется в БД **до**
исполнения; если запись не удалась, turn завершается и side effects не выполняются. Если не
удалась запись результата после исполнения, side effect уже произошёл — это осознанный
компромисс (`AGENT_LOOP.md:35-42`, `AGENT_LOOP.md:149`).

**Финал:** текстовый ответ без tool calls; `finalize_turn` возвращает dict с
`final_response`, `api_calls`, `completed/failed/partial/interrupted`, `turn_exit_reason`,
токенами/стоимостью, `session_id` (`AGENT_LOOP.md:137-145`). Это публичный контракт для
CLI/gateway/ACP/API.

**Steer/redirect:** steering вставляется после новейшего tool row; redirect переписывает
turn; interrupt сохраняет partial stream как финальный ответ или синтезирует
«Operation interrupted…» (`AGENT_LOOP.md:120-127`).

## 2.4. Архитектура/плагины

- **Один агент, много поверхностей.** Ядро не зависит от платформы; адаптеры отвечают за
  presentation, не за политику (`ARCHITECTURE.md:7-48`).
- **Три транспорта** — единственное место, где известен провод.
- **Промпт байт-стабилен.** Три tier'а (stable/context/volatile), кэш, Anthropic cache
  breakpoints; исторические сообщения воспроизводят `api_content` — точные байты, ушедшие
  провайдеру (`AGENT_LOOP.md:62-74`).
- **Состояние — SQLite, не лог.** `SCHEMA_VERSION = 32`, но форма колонок сверяется
  декларативно при каждом writable open; WAL, один writer, `BEGIN IMMEDIATE`, bounded
  read-only pool (8 на файл, 24 на процесс), FTS5 (base/trigram/CJK), leases на turn и
  компрессию, delivery ledger, async delegation ledger (`STATE_AND_MEMORY.md:5-66`).
- **Плагины — контракты, не monkey-patching.** Manifest + `register(ctx)` + capability-гейты;
  tool override требует `plugins.entries.<id>.allow_tool_override`; ownership выводится из
  `handler.__globals__["__name__"]`, поэтому lambda не «отмывает» override (`TOOLS.md:30-32`).
- **Точки расширения:** Tool, Toolset, Platform, Provider, Memory, Context engine, Plugin,
  Skill, Cron, Hook (`ARCHITECTURE.md:148-161`).
- **Изоляции плагинов нет.** Код плагина — доверенный код в процессе; capability-гейт
  ограничивает API, не OS (`SECURITY.md:120-126`).

## 2.5. Обработка ошибок

- **Классификатор.** `ClassifiedError`/`FailoverReason` с hints `retryable`,
  `should_compress`, `should_rotate_credential`, `should_fallback`
  (`AGENT_LOOP.md:109-118`).
- **Ретраи.** `_api_max_retries` по умолчанию 3, счётчик сбрасывается на каждой итерации;
  backoff — jittered exponential; billing 402 не ретраится.
- **Fallback chain.** Перебиндит client/model/provider, переписывает prompt identity, arms
  primary cooldown, сбрасывает stale streak; eager fallback для rate-limit/billing и
  transport failures после 2 ретраев.
- **Circuit breakers.** Primary cooldown по `reset_at` или 60 с → 4 ч; credential pool
  rotation на 401/403/429/402; stale-stream breaker — 5 подряд stale attempts → abort.
- **Компрессия как транзакция состояния.** Триггеры: preflight, после tool results,
  overflow/413, вручную `/compress`, idle-gap; порог `(context_length - max_tokens) *
  threshold_percent`, floor 64K, cap 85%; anti-thrash: 2-strike probation 300 с, summary
  cooldown 600 с, structural no-op backoff; in-place compaction или rotation в child-session
  под lease (`AGENT_LOOP.md:76-107`, `STATE_AND_MEMORY.md:218-260`).
- **Падения turn'а.** `_close_durable_failed_turn` добавляет Hermes-authored assistant
  boundary, если failed turn оставил открытый user/tool row; исключение —
  context-pressure failures (tail остаётся открытым, чтобы не провоцировать growth loop).
- **Gateway.** Crash recovery по `active_turn_token`; delivery ledger восстанавливает
  финалы вместо повторной inference; unknown admission никогда не resubmit'ится.

## 2.6. Исторический референс v0.1.1

### Что Sqwidix взял у Hermes в v0.1.1

1. **Hermes как бенчмарк-конкурент с зафиксированными историческими результатами.** В
   `docs/sqwidix-v0.1.1/BENCHMARK-RESULTS.md:28-34` Hermes CLI идёт отдельной колонкой:
   маршрут `https://api.minimax.chat/v1`, модель `MiniMax-M4`, данные 08.12.2026:
   `CAN-01` — валидный XML и PNG 800×640; `CAN-02` — таймаут CLI; `CAN-03` — HTTP 429
   (`2056`). Второй маршрут `deepseek-bridge/deepseek-v4.1-flash:free` — 429 во всех трёх.
   Эти цифры с тех пор переиспользуются во всех версиях (`docs/sqwidix-v0.1.3/
   BENCHMARK-RESULTS.md:300`, `docs/sqwidix-v0.1.3/CLIENT-NEEDS.md:14`).
2. **Урок «валидный артефакт и таймаут — два независимых результата».** `V11-P1`
   (`docs/sqwidix-v0.1.1/PLAN.md:20`) требует хранить итог CLI и итоги проверок файла
   раздельно; `V11-B07` (`BUGS.md:13`) фиксирует, что Hermes создал валидный `pelican.svg`,
   а процесс превысил 280 с. Это стало нашим правилом отчёта: квитанция и рендер — разные
   результаты.
3. **«Hermes-формат» навыков.** Корневой `README.md:99-101` и `skills/hermes-reference/
   NOTICE.md` описывают формат `slug/version/applies/disabled/conflicts_with/origin/
   instructions`; 5 YAML-примеров лежат в `skills/hermes-reference/`. Это reference-подмножество,
   не исходники Hermes.
4. **Атрибуция без копирования кода.** `harness/NOTICE` фиксирует: Hermes, MIT, Copyright
   (c) 2025 Nous Research, проверено по `repo/LICENSE`; «architectural and behavioural
   reference only. No source code was copied». `THIRD_PARTY_NOTICES.md:19` повторяет это
   для всего репозитория.
5. **Интероперабельность установки скиллов.** `skills_marketplace.py:81-90` включает
   `hermes` в `VALID_TARGETS` и ставит скиллы в `~/.hermes/skills` — мы умеем ставить
   скиллы в формат Hermes.
6. **Список пробелов «как у Hermes».** Корневой `README.md:122-188` перечисляет 9 пунктов:
   роли не применялись в живом рое, навыки не грузились файлами, self-dev навык — отчёт, нет
   mini/big тиров на `spawn`, нет публичного handle ребёнка (`status/wait/cancel/result/
   reconnect` + `correlation_id`), worktree — не флаг ребёнка, память/скиллы не наследуются
   серверными детьми, только 2 роли на сервере, нет потока событий по детям и eval-метрик.

### Что с тех пор выросло иначе

| Пункт README «как у Hermes» | Состояние на `2f3ccc2` |
|---|---|
| Навыки не грузятся файлами | Закрыто: `skills/curated/*.yaml` + `skills/hermes-reference/`, `skills_progressive.py` (индекс ≤20 КиБ, `skill_view` с containment/redaction) |
| Нет `tier`/`model` на `spawn` | Закрыто частично: `actions.py:47` принимает `model` и `worktree`; `ChildManager.spawn(model=..., worktree=...)` (`children.py:93-118`) |
| Нет публичного handle ребёнка | Закрыто частично: `ChildStrategy` объявляет `child_status/cancel_child/wait_child` (`children.py:41-51`), но отдельного immutable `SubagentHandle` с `reconnect` нет |
| Worktree — не флаг ребёнка | Закрыто: `spawn` с `worktree=true` создаёт git worktree и убирает его (`loop.py:549-596`) |
| Память/скиллы не наследуются серверными детьми | Не закрыто в `server_runtime.py` (по README); локальный ребёнок получает `Shared`/`MemoryRuntime` |
| Только 2 роли на сервере | Не проверялось в этом слоте |
| Нет потока событий по детям и eval-метрик | Частично: есть `progress_heartbeat`, `breakage_report`, `handoff`, но метрик `steps/usd/escalations` по детям нет |

Уточнение хронологии: к v0.1.1 Hermes был уже не только колонкой бенчмарка. Сборка от
29.11.2026 (`README.md`, «Harness — чистая сборка (Hermes-style)») зафиксировала
`harness/NOTICE`, `skills/hermes-reference/` и раздел «Чего не хватает, чтобы было „как у
Hermes“»; `hermes` как target маркетплейса появился в `skills_marketplace.py`. v0.1.1
(08.12.2026) добавил к этому бенчмарк-базу с фиксированными результатами. То есть Hermes —
**исторический референс формата и поведения**, а не источник кода.

### Что у Hermes всё ещё есть ценного, чего у нас нет

1. **Cron/планировщик** — `cron/jobs.json` + `cron/scheduler.py`, at-most-once, catch_up,
   ledger, delivery. У нас в `harness/src/` планировщика нет; в `backend/swarmdeck/services/
   schedule.py` есть разбор `daily/interval/cron` для серверного Wire v0.2, но это AGPL-бэкенд
   и не харнесс. См. `PROPOSALS.md` S138-09.
2. **Долговременная память** — `MEMORY.md`/`USER.md` с бюджетами, threat scan и frozen
   snapshot. У нас память между запусками сознательно запрещена решением владельца
   (`docs/harness/КОНТРАКТ-ПОВЕДЕНИЯ.md:16-17`). Не берём (S138-12).
3. **Плагины как пакеты** — manifest + `register(ctx)` + capability-гейты. У нас есть MCP,
   hooks, slash-команды и скиллы, но нет устанавливаемого пакета-плагина с манифестом.
   Частично берём (S138-02, S138-03).
4. **Поиск по сессиям (FTS5)** — `session_search` с discovery/scroll/read/browse. У нас есть
   `sqwidix sessions` и `code_search`, но полнотекстового поиска по транскриптам нет.
   Кандидат на отдельное предложение (не включён: вне фокуса слота).
5. **Gateway-поверхности (Telegram и др.)** — у нас уведомления в Telegram есть, двустороннего
   gateway нет. Не берём в этом слоте (S138-13 — skip).
6. **Progressive disclosure скиллов и curator** — у нас progressive index есть; curator
   (авто-управление только `created_by: agent`, архив вместо delete) нет.

### Что стоит пересмотреть

- **Формат скиллов.** Наш `skills/curated` использует Hermes-подобный YAML, но без
  `references/`, `templates/`, `assets/`, `scripts/` и без `metadata.hermes`. Если развивать
  скиллы, стоит взять структуру каталога Hermes, а не только поля.
- **Правило «bundled wins over user/project»** для движков памяти/контекста
  (`CLI_CONFIG_PLUGINS_CRON.md:226`). У нас один движок; правило пригодится, если появится
  каталог провайдеров.
- **«Silence is not consent»** и floors до bypass — у нас JEV и роли уже дают fail-closed,
  но явного списка hardline-действий (кроме текстовых правил JEV) нет.

---

# 3. Сравнение с нами

| Измерение | Sqwidix (`2f3ccc2`) | dsh (`741a7ae`) | Hermes (`f301e86`/`e385ca1`) |
|---|---|---|---|
| Форма | монолитное Python-ядро + CLI/TUI; web — контракт `optional://harness/web` без сервера | TS-монорепо, всё-плагины на Cordis; web-first | монолитный Python-агент, много ingress-поверхностей |
| Основной вход | `sqwidix chat` (TUI) / `sqwidix run` (headless) | `dsh web` | `hermes` (CLI/TUI), gateway |
| Плагины | MCP (stdio, allowlist), hooks (12 событий), slash-команды, скиллы; всё fail-closed и с sha256 | всё — плагины; in-process, pnpm, версии/совместимость, HMR, маркет | manifest + `register(ctx)`, capabilities, consent; код доверенный |
| Протокол действия | ровно один JSON `{action, params}` за шаг, строгая схема, 5 ошибок → стоп | нативные tool calls, turn/step, waterfalls, parallel/exclusive | нативные tool calls, 3 транспорта, persist-before-execute |
| Лимиты | мягкие шаги/минуты/деньги off; физический бюджет токены/секунды/циклы off; A20 | retry-политика, компакция; пользовательского бюджета шагов нет | `max_iterations` + `iteration_budget` + grace-call |
| Память | между запусками нет (решение владельца); в ранне — Shared/MemoryRuntime | встроенной нет; MCP-память default-off | MEMORY.md/USER.md + один внешний provider |
| Cron | нет в харнессе; разбор расписаний — в AGPL-бэкенде | Host Schedule (RFC 5545) + Automation tasks | `cron/jobs.json` + scheduler, at-most-once |
| Web | контракт: status/review/steer, опционально | полноценное приложение (87 пакетов `packages/client`, 68 `ui-*`) | нет |
| Approvals | JEV (отдельный мост, пороги, «почти-нет», агрегаты) + роли + подписи | `ctx.approval`, ask/never, fail-closed | floors + manual/smart/off + YOLO |
| Sandbox | нет shell; границы — рабочая папка + секреты + JEV | bwrap/Landlock/Seatbelt/ACL, 3 режима | нет sandbox (docker как backend) |
| Состояние | `session.jsonl` + `checkpoint.json` + `handoff.jsonl` + артефакты TTL | append-only session log + проекции + миграции поколений | SQLite schema 32 + FTS5 + leases |
| Ошибки | 5 протокольных → стоп; JEV fail-closed; handoff `died/unknown` | EMPTY_RESPONSE retryable, retry policy, request-error waterfall | классификатор, 3 ретрая, fallback, breakers |
| Размер | 40 698 строк Python в `harness/src/harness` (40 741 во всём `harness/src`), 181 тест-файл | 312 880 строк TS, 8 395 файлов | 2 595 `.py`, 94 МБ sparse |

---

# 4. Аудит лишнего

## 4.1. Что Sqwidix тащит, а dsh/Hermes обходятся без этого

Цифры — из `wc -l` по нашему дереву на `2f3ccc2`.

| Наша подсистема | Объём | Есть ли у dsh | Есть ли у Hermes | Вывод |
|---|---|---|---|---|
| `distributed/` (admission, leases, orchestrator, placer, pull, registry, scaling, store, worktree) | ~3 900 строк | нет распределённого планировщика; есть subagent/agent-team | нет; есть gateway FIFO и delegation | **Лишнее для single-machine харнесса.** Оставить как отдельный gate/эксперимент, не тащить в 0.1.4.0-ядро |
| `sync_transport.py` (2 036) + `self_install.py` (569) + `self_install_worker.py` + `remote_mode.py` | ~2 700 | нет self-install; Desktop несёт свой рантайм | `hermes update`, но не SSH-self-install | **Лишнее для OSS-ядра**, но это наш server-продукт; держать вне core-пути |
| `owner_client.py` (851) + `client_session.py` (618) + `parity_client.py` (539) | ~2 000 | SDK/JSON-RPC вместо REST-клиента | API-клиент внутри gateway | **Толстый клиент к AGPL-бэкенду.** Кандидат на сжатие: клиент нужен только для server-режима |
| `cycle*.py` (cycle 740, cycle_protocol 501, cycle_cli 327, cycle_export 121, _cycle_entry 77) | ~1 770 | session log + SDK + ACP | TUI gateway JSON-RPC | **Наш собственный протокол поверх sidecar.** Оправдан Desktop-контрактом, но это третья поверхность после CLI/TUI и sidecar |
| `rust_profile.py` (603) + `rust_supervisor.rs` | ~600+ | нет | нет | Профилирование Rust-супервизора; полезно, но не харнесс-функция |
| `review.py` (620) + `reviewer.py` + `self_review.py` + `arbiter.py` + `ideas.py` + `findings.py` + `anti_lazy.py` + `validation_policy.py` | ~1 500 | нет (есть feedback/plan) | нет (есть background review памяти/скиллов) | **Наш self-dev/review-контур.** Ни один конкурент не несёт этого в ядре; держать как продуктовую надстройку |
| `desktop_workspace.py` (629) + `desktop_contract.py` + `desktop_resources.py` | ~800 | Desktop — отдельное приложение | Hermes Desktop — отдельно | Наш Desktop-контракт в ядре; можно вынести в отдельный пакет |
| `memory.py` (302) + `memory_runtime.py` (138) + `project_memory.py` (125) | ~565 | нет встроенной памяти | 2 файла + provider | При запрете памяти между запусками это только ран-тайм Shared; проверить, не дублирует ли `project_memory` |
| `skills_kb.py` (594) + `skills.py` (338) + `skills_progressive.py` (127) + `skills_marketplace.py` (308) | ~1 370 | skill-пакеты + маркет | skills + hub | Сопоставимо; не лишнее |
| `mcp.py` (159) + `mcp_stdio.py` (322) | ~480 | MCP client/manager/resources (~5 пакетов) | `mcp_tool.py` + discovery | Компактнее конкурентов |
| `hooks.py` (342) | 342 | события Cordis (везде) | `VALID_HOOKS` + `register_hook` | Сопоставимо |

**Отдельно: JEV.** `jev.py` (284) + мост + `jev.log` + агрегаты — отдельный сервис, которого
нет ни у dsh (approval seam), ни у Hermes (guardian LLM внутри approvals). Это наша
осознанная граница безопасности (T-31/T-35/T-37), но это и лишняя поверхность: второй процесс,
сетевой вызов, пороги в коде. Решение владельца — оставить; в аудит лишнего записываем как
«дорого, но обосновано».

**Чего у них нет как класса (наши подсистемы, отсутствующие у обоих):**

- JEV как отдельный классификатор с «почти-нет» и агрегатами;
- `handoff.jsonl` с `died/unknown` после SIGKILL и правилами resume;
- `breakage_report` (cause/detail/action, идемпотентность, retry, таймаут);
- `progress_heartbeat` раз в ~10 минут;
- артефакты с TTL 7 дней и скриншоты только путём (T-36);
- контракт поверхностей `surfaces.py` с тестами (23 теста);
- parity-тест порта инструментов (T-15/T-38);
- distributed gate с SQLite/Git-worktree.

## 4.2. Что dsh/Hermes тащат, а нам не нужно

| Их подсистема | Объём/факт | Почему нам не нужно |
|---|---|---|
| Плагины in-process + pnpm + HMR + version exemptions | весь `packages/boot/*`, 68 UI-пакетов | наш эквивалент (MCP/hooks/commands/skills) уже fail-closed и без установки произвольного кода |
| Web-приложение | 87 пакетов `packages/client`, 312 880 строк TS во всём `packages`+`apps` | наш продукт — харнесс, web только status/review/steer |
| SQLite-состояние + FTS5 + миграции поколений | Hermes schema 32, 1 853 строки docs/session.md у dsh | `session.jsonl` + `checkpoint.json` + `handoff.jsonl` достаточно для CLI |
| Gateway на 6 платформ + pairing + delivery ledger | Hermes `gateway/` | у нас Telegram-уведомление и owner API; двусторонний gateway — отдельный продукт |
| HTTP API OpenAI-совместимый | Hermes `api_server.py` | API-ключ = root, RCE-риск (SECURITY.md §11); у нас owner API с cookie/CSRF |
| Persistent memory | Hermes MEMORY.md/USER.md | запрещено решением владельца |
| Terminal backends (docker/ssh/modal/daytona/vercel) | Hermes `tools/terminal_tool*` | у нас нет shell вообще (T-32) |
| Code kernel / `execute_code` | Hermes `tools/code_kernel.py` | тот же запрет shell; arbitrary Python = RCE |
| Computer-use / browser-use Stagehand | dsh `packages/browser-use`, `computer-use` | у нас браузер через Playwright-драйвер, без arbitrary Python |
| Agent Teams / task board | dsh `packages/team` | у нас `spawn` + `wait_children` + роли |
| Office-kit / document tools | dsh `packages/document` | вне фокуса |
| Voice / read-aloud / translation | dsh `packages/*` | вне фокуса |

---

# 5. У нас лучше

Каждый пункт — с доказательством из нашего кода/документов.

1. **Один JSON-action за шаг — предсказуемый разбор и права.**
   `loop.parse_action` (`loop.py:89-137`) требует ровно один объект `{action, params}`,
   отвергает повторяющиеся поля (`duplicate_field`), `NaN/Infinity` (`invalid_constant`),
   лишние поля; `actions.validate` (`actions.py:75-98`) проверяет обязательные/лишние
   параметры и форму `finish.assumptions`. У dsh и Hermes модель отвечает нативными
   tool-call'ами, и каждый провод (Chat Completions / Anthropic / Responses) имеет свои
   quirks; Hermes прямо документирует «mode-flip races видны в warning'ах»
   (`AGENT_LOOP.md:60`). Наш протокол дешевле в отладке и не зависит от провайдера.

2. **Нет shell — радикально меньше поверхность атаки.**
   В таблице действий `shell` отсутствует и не будет (`actions.py:3`, T-32); контракт
   повторяет это трижды (`КОНТРАКТ-ПОВЕДЕНИЯ.md:72-74`). У Hermes главный риск —
   «prompt injection → terminal, критический» (`SECURITY.md:143`), а `execute_code` и
   `browser_exec` — arbitrary host Python (`SECURITY.md:50,60`). У dsh bash/PTY есть, и
   sandbox — только файловые эффекты, сеть вне модели (`docs/subsystems/sandbox.md:11`).

3. **JEV: отдельный дешёвый судья с накопленным сомнением и агрегатами.**
   Пороги 0.6/0.4 в коде, «3 почти-нет подряд на то же действие → блок», сбой моста
   блокирует опасное и пропускает обычное, `jev.log` с агрегатами и `kind=summary`
   (`КОНТРАКТ-ПОВЕДЕНИЯ.md:100-137`, `jev.py` 284 строки). У dsh approval — вопрос
   человеку/ACP; у Hermes — guardian LLM, но без счётчика повторного сомнения и без
   агрегатов в журнале.

4. **Fail-closed расширения без установки произвольного кода.**
   MCP: только stdio, HTTP — probe-only, allowlist инструментов на сервер, запрет в
   `read_only`/`waiting_plan`/read-only субагенте, 16 КиБ вывод + артефакт + redaction +
   `<untrusted_content>` (`mcp.py:16-17,107-149`). Hooks: 12 событий, command-хуки
   fail-closed при ошибке/таймауте, минимальный env, sha256-trust, HTTP-хуки запрещены
   (`hooks.py:49-62,160-166,193-194,297-299`). Команды: `.harness/commands`, sha256-trust,
   inline shell запрещён, single-pass подстановка (`commands.py:61-72,121-123`).
   У dsh плагин исполняется in-process вне sandbox (`packages/boot/plugin-manager/README.md:31`);
   у Hermes код плагина — trusted code, capability-гейт ограничивает API, не OS
   (`SECURITY.md:120-126`).

5. **Терминальная квитанция и resume после SIGKILL.**
   `handoff.jsonl` — история квитанций, `handoff.json` — статус корня; первое чтение после
   смерти процесса сохраняет `died/unknown`, живая попытка отвечает «сессия занята», а не
   предыдущим статусом (`harness/README.md:138-144`). У Hermes есть delivery ledger
   (at-least-once) и crash recovery gateway, но нет CLI-квитанции с `died/unknown`; у dsh
   headless просто печатает ответ.

6. **A20-совместимые лимиты и fail-closed проверка значений.**
   По умолчанию мягких лимитов нет; `steps/minutes/usd` → финальный ход и `partial`;
   `hard_usd` → стоп без финального хода; физический бюджет `tokens/seconds/cycles` — off
   по умолчанию и проверяется **до** вызова (`limits.py:203-227`). `nan/inf/bool/huge-int`
   не отключают лимит молча (`finite_limit`, `bad_limit`, `invalid_limit`). У Hermes
   компрессия и iteration budget завязаны на токены, у dsh компакция — на контекст; мы
   следуем A20 и не вводим потолков по токенам в промптах/проверках.

7. **Контракт поверхностей как тестируемый инвариант.**
   `surfaces.py` фиксирует CLI/TUI primary, web optional thin (только `status/review/steer`),
   panel internal вне OSS; `validate_surface`/`assert_surface_mix` отвергают дрейф, 23 теста
   в `tests/test_harness_first_surfaces.py` (`surfaces.py:127-194`). У dsh web — основной
   вход, TUI нет; у Hermes web нет, а TUI и gateway равноправны. Наша граница «продукт —
   харнесс» проверяется машиной, а не декларацией.

8. **Компактность и отсутствие миграционного долга.**
   40 698 строк Python против 312 880 строк TS (8 395 файлов) у dsh и 2 595 `.py` у Hermes.
   `session.jsonl` версии 1 не требует поколений/миграций; компакция — 84 строки
   (`compaction.py`) против 285 строк docs/subsystems/compaction.md у dsh и 32-й схемы
   SQLite у Hermes. Меньше кода — меньше рисков.

9. **Артефакты и скриншоты не раздувают контекст.**
   `browser_screenshot` пишет файл, в контекст и журнал идёт только путь; TTL 7 дней
   (`КОНТРАКТ-ПОВЕДЕНИЯ.md:152-157`). У Hermes spillover — preview + путь в cache, но TTL
   и «только путь» не зафиксированы как правило; у dsh вложения и image-offload сложнее.

10. **Один бинарь, два режима, без сервера.**
    `harness local init/doctor/run` — standalone-рантайм без `[server]`, `[owner]` и облачных
    ключей (`harness/README.md:302-316`). У dsh web-first и требует Node/pnpm-сборку; у Hermes
    gateway — отдельный процесс с control socket и single-instance.

---

# 6. Ограничения разбора

- Код dsh и Hermes не запускался: запрещены установки и live-прогоны. Web-UI dsh описан по
  документации и скриншотам апстрима, не по нашему прогону.
- Hermes разобран по reverse-документам (они привязаны к `f301e86`) и точечной сверке с
  `repo/` (HEAD `e385ca1`). Номера строк в цитатах — из документов копии.
- Локальный `reference/deepseek-harness/ОБНОВЛЕНИЕ.md` описывает **другой** продукт —
  Tauri-десктоп `dsh-tauri/deepseek-harness-desktop` 0.34.0 (AppImage), а не официальный
  `deepseek-ai/deepseek-harness`. В официальном репозитории `dsh-tauri` не упоминается;
  Desktop там — Electron (`apps/desktop`). См. `REMAINING.md` B2.
- Цифры объёма — только из `wc -l`, `find`, `ls`, `git rev-parse`; оценочных цифр нет.
