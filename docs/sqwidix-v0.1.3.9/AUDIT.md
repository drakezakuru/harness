# 0.1.3.9 — ZCode (самоаудит, закрытый — только наблюдения) + резерв: Codebuff/Freebuff

**Дата:** 2026-12-11.
**Слот:** 0.1.3.9 серии харнесс-исследований (см. `docs/sqwidix-v0.1.4.0/PLAN.md`).
**База разбора:** `2f3ccc2` (ветка `harness-study/0.1.3.9-selfaudit`).

## Метод и ограничения наблюдения

Я — субагент, работающий **внутри** ZCode 4.2.0 (desktop-приложение Electron 44.7.0, Linux
x64 AppImage), поэтому предмет аудита — собственный харнесс. Источники только наблюдаемые:

1. **Собственный контекст сессии:** системный промпт, набор инструментов и их описания,
   системные напоминания (todo, среда), загруженный скилл `agent-worklog`, сообщения
   координатора, `RespondToCoordinator`.
2. **Файловая система (структура, без секретов):** `~/.zcode/`, `~/.zcode/cli/`,
   `~/.zcode/cli/plugins/cache/`, `~/.zcode/skills/`, `~/.agents/skills/`, `~/.zcode/agents/`.
   Файлы, способные содержать ключи/токены (`cli/config.json`, `v2/config.json`,
   `v2/credentials.json`, `v2/provider_config.json`, `secrets/`), **не открывались** — фиксируется
   только факт существования по имени.
3. **Публичные артефакты:** SKILL.md скиллов и плагинов, `plugin.json`-манифесты,
   README плагинов, `known_marketplaces.json`, лог запуска приложения (без секретов).

Ограничения:

- Исходники ZCode закрыты; внутренние механизмы не исследовались и не декомпилировались.
  Всё, что не видно напрямую, помечено **[гипотеза]**.
- Интерфейс десктоп-приложения (кнопки, панели, настройки) изнутри сессии виден только
  косвенно: через описания инструментов и публичные документы плагинов. Где так — пометка.
- Сессионные операции (лист/форк/пин/архив) в UI не наблюдались; наблюдается только
  файловая раскладка сессий.
- Планировщик (cron) в этой сессии не выдан как инструмент — «нет» относится к моему
  набору, а не к продукту в целом.
- Живых прогонов моделей и тестов не делалось; цифры — только из машинных источников
  (`ls | wc -l`, `wc -l`, вывод CLI).

Каждый факт ниже помечен: **[наблюдение]** — прямое свидетельство (файл, вывод команды,
собственный опыт хода); **[гипотеза]** — вывод из наблюдений, не подтверждённый напрямую.

---

## 1. ZCode (самоаудит)

### 1.1 Объект

- **[наблюдение]** Продукт — десктоп-приложение ZCode 4.2.0 (Electron 44.7.0), запускается из
  `ZCode-4.2.0-linux-x64.AppImage`; в логе запуска: `[arms] electron initialized env=prod
  version=4.2.0`, deep-link схема `zcode`, Chrome-extension bridge на порту 47822,
  crash-reporter с `remoteCrashReporterEnabled=true` и каталогами `~/.zcode/v2/crash/{live,archive}`.
- **[наблюдение]** Внутри AppImage есть бинарь `zcode` (Electron main). Запуск
  `<mount>/zcode --help` **не печатает CLI-справку**, а поднимает десктоп-приложение
  (в выводе — startup-логи, затем процесс завершился по закрытию stdout). То есть в этой
  сборке `--help` — не CLI-поверхность.
- **[наблюдение]** Пользовательские каталоги: `~/.zcode/` (AGENTS.md, agents, skills, cli, v2,
  secrets, backup, preinstalled-tools), `~/.agents/` (skills, commands, mcp).
  Секретные файлы существуют (`~/.zcode/secrets/`, `~/.zcode/cli/config.json` с 8 бэкапами,
  `~/.zcode/v2/{config,credentials,provider_config}.json`) — не открывались.
- **[наблюдение]** Масштаб экосистемы на этой машине: 45 скиллов в `~/.zcode/skills`,
  146 в `~/.agents/skills`, 19 каталогов официальных плагинов в кэше, 11 файлов ролей
  субагентов, 199 каталогов сессий в `~/.zcode/cli/agents`, 873 каталога exec-сессий,
  1495 каталогов артефактов.

### 1.2 Интерфейс

- **[наблюдение]** Основная поверхность — десктоп-чат (Electron). Внутри — сайд-панели
  вьюверов документов: плагины `documents` (Word), `pdf`, `presentations` (PPTX),
  `spreadsheets` (XLSX). Манифест `documents/.zcode-plugin/plugin.json` объявляет
  `ui.surfaces`: `{id: "documents", resourceUri: "ui://documents/panel.html",
  availability: "session"}` и MCP-сервер, через который агент делает `open_document`,
  `read_document`, `search_document`, `show_in_viewer` (подсветка цитаты в панели).
- **[наблюдение]** `AskUserQuestion` — структурированный вопрос владельцу: 1–4 вопроса,
  2–4 опции, `multiSelect`, свободный ответ «Other», `preview` (markdown/код/макет в
  side-by-side). Описание прямо ограничивает применение: «use only when blocked on a decision
  that is genuinely the user's to make».
- **[наблюдение]** Todo-панель: `TodoWrite`/`TodoRead` со статусами
  `pending|in_progress|completed` и приоритетами; харнесс сам шлёт системные напоминания,
  если список давно не обновлялся (в этой сессии — дважды).
- **[наблюдение]** Разрешения и sandbox: в описании `Bash` есть `dangerouslyDisableSandbox`
  (значит по умолчанию команды идут в sandbox и требуют подтверждения при выходе за него);
  в environment-блоке — запрет workspace-контролируемых `adb` и политика «скачанные файлы —
  недоверенные данные, распаковывать в отдельный пустой каталог, Python запускать с `-I`».
- **[наблюдение]** Фоновые задачи: `Bash run_in_background` — команда detached, «You will be
  notified when it exits»; `TaskStop` останавливает фоновую задачу по id. Уведомление
  приходит как отдельное системное сообщение (описание инструмента).
- **[наблюдение]** Локальные ссылки на файлы: описание `Read` требует абсолютный путь;
  `Write`/`Edit` работают по абсолютным путям; в тексте ответа пути принято давать
  абсолютными (инструкция субагенту).
- **[наблюдение]** Markdown-рендер ответа и вид терминала/чата изнутри сессии не наблюдаемы —
  **[гипотеза]**: десктоп-чат рендерит markdown (это следует из формата ответов и `preview`
  в AskUserQuestion, но прямого свидетельства из моей позиции нет).
- **[наблюдение]** Мультимодальный ввод: `Read` читает изображения (PNG/JPG/…) и видео
  (MP4/MOV/WEBM) и «presents them visually» — то есть картинка попадает в контекст модели.
- **[наблюдение]** Плагинные панели и устройства: `android-emulator` и `ios-simulator`
  (MCP stdio + skill), `zcode-cua`/`computer-use` (управление рабочим столом),
  `browser-use` (IAB/extension/cdp), `image-search` (MCP поиска изображений),
  `design` (74 design-skeleton, 23 design-system, 11 craft-guide), `visualize` (Gen UI).
- **[наблюдение]** Слэш-команды: пользовательские `~/.agents/commands/superset/*.md`
  (`/superset:doctor`, `:setup`, `:feedback`, `:10x`); вложенные каталоги дают имя с
  двоеточием; плагины добавляют свои команды (`android-dev`). Публичный гайд описывает
  меню `/` в поле ввода.

### 1.3 Функциональность

**Инструменты.** **[наблюдение]** В этой сессии модель видит: `Read`, `Write`, `Edit`,
`Bash`, `Skill`, `AskUserQuestion`, `TodoWrite`, `TodoRead`, `WebFetch`, `TaskStop`,
`RespondToCoordinator`, `mcp__node_repl__js` (Browser/Computer Use), `mcp__lazyweb__*`
(discovery + JS-композиция вызовов), сторонний MCP `mcp__blender__*` (3D/изображения/видео/
Gaussian world, 13 инструментов) и плагинные MCP-наборы
`mcp__plugin_{documents,pdf,presentations,spreadsheets}_*` (вьюверы). Именование MCP-инструментов:
`mcp__<server>__<tool>` и `mcp__plugin_<plugin>_<server>__<tool>`.

**Скиллы.** **[наблюдение]** Скилл = каталог с `SKILL.md`; в контекст всегда попадает только
имя+описание+путь, тело загружается инструментом `Skill` по требованию (progressive
disclosure). Два пользовательских корня: `~/.zcode/skills` и `~/.agents/skills`; при
одноимённых «первый в порядке обнаружения выигрывает» (user scope приоритетнее workspace,
`.zcode` раньше `.agents`, плагины — lowest). **[наблюдение, документ]** Скиллы могут
приходить из плагинов; плагин `zcode-guide` — чисто контентный (6 скиллов диагностики
конфигурации), `browser-use` — 2 скилла + runtime.

**Плагины.** **[наблюдение]** Плагин = каталог с манифестом `.zcode-plugin/plugin.json`
(совместимые имена `.claude-plugin/`, `.codex-plugin/`); поля: `commands`, `skills`,
`hooks`, `mcpServers`, `agents`, `ui.surfaces`; `channels/lspServers/outputStyles/settings`
записываются, но не исполняются (по публичному гайду). В кэше 19 официальных плагинов,
два маркетплейса: `claude-plugins-official` (289 плагинов, GitHub) и
`zcode-plugins-official` (67, CDN). Встроенный плагин можно отключить, но не удалить.

**Команды и хуки.** **[наблюдение, документ]** Слэш-команды — `.md` с frontmatter,
подстановка `$ARGUMENTS`/`$1`; конфликты решаются «первый по имени выигрывает».
Хуки — ровно 7 событий: `SessionStart`, `UserPromptSubmit`, `PreToolUse`,
`PermissionRequest`, `PostToolUse`, `PostToolUseFailure`, `Stop`; конфиг-хуки требуют
`hooks.enabled: true`, хуки плагинов включают раннер автоматически.

**MCP.** **[наблюдение, документ]** Скоупы user/workspace/plugin; MCP-серверы из **всех**
скоупов, включая workspace, «trusted and auto-connect by default» — это осознанный риск
продукта (в гайде есть предупреждение «open only workspaces you trust»). Плагинные серверы
запускаются через host-процесс `zcode.cjs __zcode-plugin-host` с `ELECTRON_RUN_AS_NODE=1`,
`isolation: "workspace"`, env `ZCODE_PROJECT_DIR`/`ZCODE_PLUGIN_ID`.

**Субагенты.** **[наблюдение]** Типизированные роли — markdown-файлы `~/.zcode/agents/*.md`
с frontmatter: `name`, `description`, `color`, `tools` (allow-list), `disallowedTools`,
`injectAgentsMd: true`, далее тело-промпт. На машине 11 ролей: architect-reviewer,
backend-developer, blender-3d-artist, code-reviewer, debugger, graphics-engineer,
orchestrator, performance-engineer, security-auditor, test-automator, ui-designer.
Я сам запущен как субагент с отдельным системным промптом и моделью; промежуточные ответы
координатору — через `RespondToCoordinator`, финал — обычным ответом.

**Память.** **[наблюдение]** `~/.zcode/AGENTS.md` (глобальные инструкции пользователя — они
в моём контексте) + workspace `AGENTS.md`; порядок вставки: user первым, workspace позже
(workspace может сузить/переопределить). Плюс `~/.zcode/cli/memories/projects/<slug>/` —
6 каталогов проектной памяти (имена наблюдаемы, содержимое не читалось) и пользовательский
скилл `memory` в `~/.agents/skills`.

**Планировщик / idle.** **[наблюдение]** В моём наборе инструментов нет cron/периодических
задач (`CronCreate` не выдан, хотя упомянут в постановке задачи). В `~/.zcode/v2/` есть
`tasks-index.sqlite`, `bot-state.v3.json`, `coding-plan-cache.json` — **[гипотеза]** это
состояние десктопных задач/ботов, не харнесс-планировщик. Idle-задачи не наблюдались.

**Сессии.** **[наблюдение]** Файловая раскладка: `~/.zcode/cli/agents/sess_<uuid>/` содержит
подкаталоги `agent_<uuid>` (по одному на агента/субагента), `~/.zcode/cli/exec/sess_*` —
shell-снапшоты и bash-startup на сессию, `~/.zcode/cli/artifacts/sess_*` — артефакты,
`~/.zcode/cli/rollout/model-io-sess_*.jsonl` — журнал model-I/O, `~/.zcode/cli/log/
zcode-YYYY-MM-DD.jsonl` — дневные логи, `~/.zcode/cli/db/db.sqlite` — общая БД.
**[гипотеза]** лист/форк/пин/архив сессий в UI есть (следы: плагин
`restore-legacy-sessions`, `backup/cli-*`), но операции изнутри сессии не наблюдаемы.

**Лимиты доступа (наблюдаемые).** **[наблюдение]** workspace-контролируемые `adb`
блокируются; sandbox Bash; политика недоверенных скачиваний; платные MCP-генераторы
требуют явного согласия пользователя (описания `generate_3d`/`generate_image`/
`generate_video`/`generate_gaussian_world` подчёркивают стоимость и «не дублировать»).

### 1.4 Протокол действия

- **[наблюдение]** Ход = текст + один или несколько tool calls в одном блоке. Независимые
  вызовы рекомендуется объединять («make all of the independent calls in the same block»);
  на практике два параллельных `Bash` в одном блоке исполнились.
- **[наблюдение]** Планирование: `TodoWrite` (полный список при каждом обновлении, один
  `in_progress`), плюс системные напоминания о todo. Plan-mode с approval-гейтом упомянут
  в описании `AskUserQuestion` (`EnterPlanMode`/`ExitPlanMode`), но **в моём наборе
  инструментов его нет** — **[гипотеза]** plan-mode доступен основному агенту/в UI, а не
  субагенту.
- **[наблюдение]** В системный промпт и описания инструментов вшита политика:
  «Complete the task fully—don't gold-plate», git-правила (коммит/push только по просьбе,
  сначала ветка; `gh` CLI; `@name` — только реальный логин), запрет эмодзи в ответах,
  абсолютные пути, «no colon before tool calls», запрет писать отчёты в .md-файлы.
- **[наблюдение]** Субагент-протокол: координатор может прислать сообщение во время работы;
  ответ — `RespondToCoordinator` (короткий статус), не текст ассистента; финальный ответ —
  результат для родителя. Это отдельная поверхность, которой нет в обычном CLI-цикле.
- **[наблюдение]** Контекст-менеджмент: в этой сессии компакция не срабатывала и не
  наблюдалась. Видимы только инструментальные пределы: `Read` — 2000 строк по умолчанию,
  изображения — `max_size`, `WebFetch` — кэш 15 минут, MCP-ответы — байтовые лимиты.
  **[гипотеза]** долгие сессии ZCode сжимает внутренне (механизм не наблюдаем).
- **[наблюдение]** Skill-загрузка: `Skill` вставляет тело `SKILL.md` в текущий ход; в
  системном напоминании заранее перечислены имя+описание+путь всех доступных скиллов
  (45+146+плагинные). Это тот же progressive-disclosure, что у нас в
  `harness/src/harness/skills_progressive.py`.

### 1.5 Обработка ошибок

- **[наблюдение]** Ошибка инструмента возвращается модели как результат (exit code +
  stdout/stderr) и не роняет ход: `which zcode` вернул код 2 — я продолжил; `zcode --help`
  поднял приложение — я проверил `pgrep` и продолжил. Харнесс сам ретраев не делал.
- **[наблюдение]** Таймауты заданы на инструмент: `Bash` default 120 000 ms, max 600 000 ms;
  `mcp__node_repl__js` — `timeout_ms` (по умолчанию 60 000, max 120 000);
  `generate_3d`/`generate_image`/`generate_video` — `wait_seconds` ≤ 45, затем job-handle
  для продолжения ожидания; `WebFetch` — 15-минутный кэш.
- **[наблюдение]** Отказ/подтверждение: permission-система и sandbox (по описанию Bash);
  `TaskStop` для фоновых задач; прерывание субагента — сообщением координатора.
- **[наблюдение]** Плагинные MCP-серверы имеют собственные error-модели: `BrowserCommandError`
  у browser-use (действие бросает ошибку), `isError` в MCP-ответах Lazyweb.
- **[гипотеза]** Пустой ответ модели и «зацикливание» обрабатываются внутри ZCode (счётчиков
  шагов/ошибок протокола в моём контексте нет); прямых свидетельств изнутри нет.
- **[наблюдение]** В этой сессии не наблюдалось: deny по permission, таймаут инструмента,
  падение субагента, пустой ответ модели. Всё выше — из описаний и файловой раскладки.

### 1.6 A20-совместимость

- **[наблюдение]** В системном контексте и описаниях инструментов **нет** параметра
  `max_output_tokens` и нет указаний «уложись в N токенов/КБ». Ответы модели не урезаются
  видимым образом; бюджет ограничен **временем** (таймауты инструментов) и **объёмом
  вызова** (wait_seconds, лимиты MCP-вызовов), не токенами ответа.
- **[наблюдение]** Явные лимиты, которые видны: `Bash` 120/600 с; `js` 60/120 с; Lazyweb
  16 вызовов / 90 с / 64 KiB кода / 512 KiB ответа; image max_size; `Read` 2000 строк;
  `generate_video` ≤ 15 с клипа. Это ограничения **инструментов**, не ответа модели.
- **[наблюдение]** Счётчика шагов и сообщений «осталось N шагов» в моём ходе нет;
  ограничение шагов субагента задано координатором в постановке задачи (правила слота),
  а не харнессом.
- **[гипотеза]** Компакция контекста (если есть) может быть единственным местом, где ZCode
  «режет» историю; в короткой сессии не наблюдалась.
- **Вывод:** по A20 ZCode совместим — видимых лимитов по токенам на ответ нет; бюджет
  управляется временем и границами инструментов. Наш `limits`-модуль строже и явнее
  (токены/секунды/циклы — опционально), но по умолчанию у нас тоже `off` (A20).

### 1.7 Аудит лишнего (а): что Sqwidix тащит, а ZCode-харнесс обходится без этого

Честная оговорка: часть «лишнего» у нас — плата за слабые модели и headless-детерминизм,
а не случайный балласт. Тем не менее:

| Sqwidix тащит | ZCode обходится | Комментарий |
|---|---|---|
| Свой JSON-протокол одного действия + классификация ошибок (`native_call`/`control_chars`/`flat_action`) и точные коррекции | Нативный tool-calling провайдера: модель отдаёт structured tool calls, харнесс не парсит JSON-текст | У нас это компенсация моделей, которые не умеют native tools; ZCode живёт на нормальных провайдерах |
| `cycle_protocol.py`: 14 состояний, 10 команд, frame ≤ 64 KiB, stop-reasons, at-least-once ledger | Нет наблюдаемого цикла-протокола: ход = сообщения + tool calls | Наш протокол нужен для внешнего управления (панель/desktop); ZCode решает это UI-состоянием |
| `check_catalog.py`: 6 именованных пресетов проверок с клиентской валидацией | Проверки запускаются через `Bash`/`run_terminal_command` | Наш каталог — для безопасного удалённого запуска; у ZCode этой поверхности нет |
| `skills_marketplace.py`: собственный индекс на raw.githubusercontent + SHA-256 | Маркетплейсы плагинов (два, 289+67) | Наш реестр — минимальный; ZCode — полноценная экосистема |
| `distributed/` (registry, leases, fencing, placement, scaling) | Нет распределённого планировщика в харнессе | Наша фича для роёв; для одиночного агента — лишний вес |
| `self_install.py`, `handoff.py`, `server_*` | Нет наблюдаемого self-install/серверного рантайма | Наши серверные фичи; ZCode — десктоп |
| `execution_policy.py`, `desktop_contract.py`, `desktop_resources.py` | Нет наблюдаемого контракта execution-policy | Наш десктоп-слой; у ZCode это внутреннее |
| `sidecar`, `sync_transport`, `upload_client` | Нет наблюдаемого sync-транспорта | Наша фича синхронизации воркспейса |
| `parity_client`, `oss_manifest` | Нет наблюдаемого OSS-манифеста | Наши релизные артефакты |

### 1.8 Аудит лишнего (б): что ZCode тащит, а минимальный агентный цикл (эталон mini-swe-agent, 0.1.3.6) обходится без этого

| ZCode тащит | mini-swe-agent обходится | Комментарий |
|---|---|---|
| 19 плагинов + 2 маркетплейса + UI-панели вьюверов (Word/PDF/PPTX/XLSX) | Один цикл «модель → команда → наблюдение» | Вьюверы — продуктовый слой, не ядро цикла |
| 45+146 скиллов, progressive disclosure, плагинные скиллы | Нет скиллов: системный промпт + инструменты | Экосистема инструкций |
| 7 hook-событий и hook-runner | Нет хуков | |
| `TodoWrite/TodoRead` + системные напоминания | Нет todo-панели | |
| `AskUserQuestion` с опциями/preview/notes | Нет интерактивных чекпоинтов (headless) | |
| Типизированные субагенты (11 ролей) + `RespondToCoordinator` | Нет субагентов | |
| Browser Use + Computer Use через отдельный node_repl host | Нет браузера/десктопа | |
| MCP-клиент с авто-подключением всех скоупов | Нет MCP | |
| Память: AGENTS.md merge + `memories/projects` | Нет памяти между запусками | |
| Телеметрия/crash-reporter/deep-link/AppImage-установщик | Нет | |
| Плагинные генераторы (3D/видео/изображения) как MCP | Нет | |
| Skill/command/plugin discovery с precedence-правилами | Нет | |

Вывод: минимальный цикл — это ~5% наблюдаемой функциональности ZCode. Вопрос не «что
лишнее вообще», а «что из этого нужно Sqwidix как headless-харнессу»: вьюверы, браузер,
субагенты и скиллы у нас уже есть в своей форме; плагинная экосистема и UI-панели —
продуктовый слой, который можно не тащить.

### 1.9 «У нас лучше» (с доказательствами) и где ZCode впереди

**Где Sqwidix впереди:**

1. **Детерминированная машинная приёмка.** `checks/corpus.py` собирает `result.json` по
   каждому кейсу (поля `case/sha/scenario/profile/stop_reason/protocol_errors/artifact_passed/
   steps/input_tokens/output_tokens/unknown_usage_calls`), `summary` даёт таблицу+JSON,
   exit 2 на нечитаемый результат. Гейты `K1–K3` (6/6 финишей, ≤2 ошибок протокола, ≤8 шагов)
   — из `docs/sqwidix-v0.1.3/PLAN.md`. У ZCode наблюдаемой машинной приёмки нет.
2. **Контракт поверхностей с тестами.** `harness/src/harness/surfaces.py` (251 строка):
   `cli/tui/web/panel`, тиры, capabilities, приватные компоненты путей, `harness surfaces`
   без конфига; тесты `tests/test_harness_first_surfaces.py`. У ZCode поверхность задаётся
   UI-продуктом, машинного контракта не наблюдаем.
3. **JEV-гейт вместо только интерактивных подтверждений.** Пороги 0.6/0.4, «почти-нет»
   3 подряд на одно действие, `jev.log` с агрегатами, fail-closed для опасных при недоступном
   мосте (`docs/harness/КОНТРАКТ-ПОВЕДЕНИЯ.md §4`). У ZCode — permission-подтверждения
   пользователя; автоматического классификатора риска не наблюдаем.
4. **Строгий MCP.** `harness/src/harness/mcp.py`: только stdio, HTTP — probe-only,
   allow-list инструментов, env-whitelist, output ≤16 KiB, fail-closed. ZCode наоборот
   авто-подключает MCP из всех скоупов, включая workspace (риск, признанный в их гайде).
5. **Доверенные команды.** `commands.py`: `.harness/commands/*.md` с sha256-trust,
   `max_permission` с сужением, запрет inline-shell, лимит 32 KiB. У ZCode командный
   frontmatter и подстановка есть, но trust-хэшей не наблюдаем.
6. **Отчёты о поломках без спама.** `breakage_report.py`: `cause/detail/action`, идемпотентность,
   retry с таймаутом, `delivered=False` в журнал; уведомление владельцу — только фатальные
   ошибки корня.
7. **Handoff-квитанции и died/unknown.** `handoff.py`: терминальный статус даже после
   SIGKILL, `died/unknown` при отсутствии квитанции, живая попытка — «сессия занята».
   У ZCode наблюдаемого эквивалента нет.
8. **Цикл-протокол и stop-reasons.** `cycle_protocol.py`: 14 состояний, 10 команд,
   `allow_once/allow_session/allow_project/deny`, `waiting_on`, `effect none/applied/unknown`,
   `stopped_reasons`. Это даёт внешнему наблюдателю однозначный статус; у ZCode состояние
   хода видно только в UI.
9. **A20 по умолчанию.** У нас `limits` все `off`, ограничивают время/шаги (и опционально
   токены/секунды/циклы). У ZCode тоже нет видимых токен-лимитов ответа — здесь паритет.
10. **Anti-lazy контракт.** `anti_lazy.py` (anti-lazy-v1): запрет «сделаю потом», заглушек,
    молчаливого сокращения объёма; `COMPLETION: DONE n/n|PARTIAL k/n`. У ZCode наблюдаемого
    эквивалента нет (есть общая инструкция «complete the task fully»).
11. **Скриптуемые операции сессий.** `sqwidix sessions list|show|export|resume|fork|archive|
    unarchive|status|events|steer|pause|unpause|cancel` — всё из CLI/JSON, без UI
    (`shots/ours-sessions-help.txt`). У ZCode операции сессий в UI изнутри не наблюдаемы,
    машинного CLI-эквивалента не видно.

**Где ZCode впереди (честно):**

1. **Экосистема скиллов/плагинов/команд/хуков.** Два маркетплейса, версии, манифесты,
   UI-панели, 7 hook-событий, discovery-precedence. У нас есть progressive skills,
   marketplace и project commands, но нет плагинов как пакетов с версиями и UI.
2. **Мультимодальность.** `Read` изображений/видео в контекст; у нас `browser_screenshot`
   кладёт только путь в артефакты (осознанное решение T-36, но модель картинку не видит).
3. **Структурированные вопросы владельцу.** `AskUserQuestion` с опциями, `multiSelect`,
   preview, notes; у нас `ask_user` с options/default/why и FIFO-store — функционально
   близко, но без preview-механики в интерфейсе.
4. **Фоновые задачи с уведомлением.** `run_in_background` + «notified when it exits»;
   у нас отмена кооперативная, фонового запуска инструмента с уведомлением нет.
5. **Типизация субагентов в UI.** 11 ролей с allow/deny инструментов и `injectAgentsMd`;
   у нас `subagent_registry.py` парсит frontmatter и роли, но deny-list/inject-AGENTS.md
   не наблюдаются как поля.
6. **Браузер/десктоп-автоматизация.** IAB, Chrome-extension bridge, CDP, Computer Use,
   скилл-гайд по безопасности страниц; у нас браузер — Playwright-инструменты в цикле.
7. **Модельный каталог и fallback-цепочки.** ZCode переключает модели в UI и хранит
   `provider_config`; у нас `[model.fallback]` и `[model.mini]` — есть, но проще.
8. **Продуктовая полировка десктопа.** Crash-reporter, deep-link, автообновление,
   панели, телеметрия — вне нашего контракта, но у ZCode это есть.

---

## 2. Резерв: Codebuff / Freebuff

**Repo:** `https://github.com/CodebuffAI/codebuff` (в клоне README уже ребрендирован в
**Freebuff** — «free AI coding agent, funded by ads»).
**Лицензия:** **Apache-2.0** (LICENSE, первые строки — Apache License 2.0) — идеи из кода
можно предлагать; код не копировался.
**SHA:** `768f49cee61463d6a7d1b04bf2d9a525ee98f3e4` (`git clone --depth 1`,
2026-12-11).
**Стек:** TypeScript/Bun; `cli/` — TUI на `@opentui/react`; `packages/{agent-runtime,
llm-providers,code-map}`; `agents/` — 42 файла шаблонов агентов; `common/src/tools` —
определения инструментов; `docs/agents-and-tools.md`.

### 2.1 Интерфейс

- **[наблюдение]** CLI TUI (`codebuff-tui`, OpenTUI+React), десктоп с параллельными
  агентами в отдельных git worktree, браузерный workspace, мобильные приложения (README).
- **[наблюдение]** Слэш-команды: `help`, `login/logout`, `new`, `compact`, `init`,
  `dashboard`, `history`, `interview`, `plan`, `review`, `queue`, `todo`, `byok`, `model`,
  `reasoning`, `end-session`, `copy/export`, `feedback`, `bash`, `theme:toggle`,
  `ads:*` (proposal/accept/undo/report/never-advertiser/proposals-off).
- **[наблюдение]** Монетизация: реклама в приложении (`cli/src/ads.ts`, `ads:undo` —
  «put back the files the last sponsored task changed»), data-use notice в README.
- **[наблюдение]** Модельный пикер с бесплатными моделями (DeepSeek V4.1 Flash, Solar,
  Muse, GPT-6 Luna и др.), BYOK; «Gemini 3.1 Flash Lite powers specialist tasks such as
  file finding and research behind the scenes».

### 2.2 Функциональность

- **[наблюдение]** Инструменты (common/src/tools/params/tool): `read_files`, `write_file`,
  `str_replace`, `apply_patch`, `propose_str_replace`, `propose_write_file`, `glob`,
  `list_directory`, `find_files`, `code_search`, `read_subtree`, `read_docs`, `read_url`,
  `web_search`, `run_terminal_command`, `run_file_change_hooks`, `spawn_agents`,
  `spawn_agent_inline`, `create_plan`, `write_todos`, `ask_user`, `think_deeply`,
  `end_turn`, `task_completed`, `skill`, `mcp` (constants), `browser_logs`,
  `generate_image`, `render_ui`, `set_output`, `suggest_followups`, `add_message`,
  `add_subgoal`/`update_subgoal`, `cloud_plan_ready`, `report_task_check`,
  `report_project_profile`, `read_tool_output`, `lookup_agent_info`, `gravity_index`.
- **[наблюдение]** 9 специализированных субагентов (README): file-finding, planning,
  editing, research, review, browser и др.; шаблоны агентов задают tool-доступ и
  `spawnableAgents`.
- **[наблюдение]** Лимиты порождения: `MAX_SPAWN_AGENTS_PER_CALL = 6`,
  `MAX_LIVE_SUBAGENTS_PER_ROOT = 20` (комментарий: «a free-mode root once fanned out to
  21 subagents in a single call»); `rootOnlySpawning` — опция SDK, у hosted Freebuff
  включена.
- **[наблюдение]** `skill`-инструмент + `/skill:<name>`; загруженный SKILL.md получает
  base directory, чтобы `scripts/`, `references/`, `assets/` резолвились от скилла.
- **[наблюдение]** Trust-gate для репозиторных `.agents` и `mcp.json`: интерактивный
  y/N-промпт с экранированием control-символов, store `trusted-agent-dirs.json` (0600),
  non-interactive — skip без записи; реестровые агенты с `handleSteps` требуют доверенного
  паблишера (eval без изоляции — признанный риск).
- **[наблюдение]** Per-turn undo (README), `ads:undo` для спонсорских задач; desktop
  изолирует агентов в отдельных git worktree.

### 2.3 Протокол действия

- **[наблюдение]** `endsAgentStep` у каждого инструмента: часть вызовов завершает шаг
  агента, часть — нет (например `create_plan` — `false`, `spawn_agents` — `true`).
- **[наблюдение]** `create_plan` пишет markdown-план в файл и **завершает ход** «to let the
  user review the plan» — дешёвый plan-mode без отдельного режима.
- **[наблюдение]** `write_todos` — плоский список `task/completed`, «send the full list again
  after each step».
- **[наблюдение]** `ask_user` — 2+ опции, UI сам добавляет «Other», `multiSelect`,
  validation (maxLength/minLength/pattern) для свободного ответа.
- **[наблюдение]** Ход завершается сам по двум пределам: **no-progress** (40 подряд шагов
  без изменения файлов и без нового tool result; только корневой ход) и **step ceiling**
  (`MAX_AGENT_STEPS_DEFAULT` / `MAX_SUBAGENT_STEPS_DEFAULT`; subagent не наследует
  родительский `maxAgentSteps`).

### 2.4 Обработка ошибок

- **[наблюдение]** `repair-tool-json.ts`: починки битого JSON (неэкранированная кавычка,
  сырой control-символ, незакрытый массив, невалидный escape) — каждая с trace-evidence и
  тестом; применяется только если результат парсится.
- **[наблюдение]** `TOOL_NAME_ALIASES`: изобретённые имена (`bash`, `run_command`,
  `exec_command` → `run_terminal_command`; `run_code_search` → `code_search`) переименовываются,
  только если у агента есть настоящий инструмент; схема затем валидирует аргументы.
- **[наблюдение]** Truncated-write guard: обрезанный tool call с незакрытыми аргументами
  отвергается с «nothing was written»; для мутационных инструментов JSON-repair
  **запрещён** («completing a cut-off content string is exactly how a file gets truncated»);
  `write_file` < 60% существующего файла 30+ строк с несбалансированными скобками — отказ.
- **[наблюдение]** Terminal broker: отдельный helper-процесс — process-group root,
  self-reap по polling родителя, без fallback на прямой spawn; ошибки старта запрещают
  запуск шелла.
- **[наблюдение]** Shell-mismatch hints: на известную диалектную ошибку добавляется одна
  строка-подсказка, stdout/stderr/exit code не меняются.

### 2.5 A20-совместимость

- **[наблюдение]** `max_tokens` прокидывается в провайдер из конфигурации
  (`maxOutputTokens`), но видимого жёсткого лимита на ответ агента в коде не наблюдалось.
- **[наблюдение]** Компакция: `MAX_OUTPUT_TOKENS = 16_384` и `SUMMARY_LIMIT = 6_000` — это
  лимиты **сводки компакции**, не ответа; бюджет сводки считается от контекста и output.
- **[наблюдение]** `read_subtree` принимает `maxTokens` — это бюджет **чтения**, не ответа.
- **Вывод:** A20-конфликта не видно; ограничители — шаги (step ceiling), no-progress и
  бюджеты чтения/сводки.

---

## 3. Что это значит для 0.1.4.0

- Приоритет — не копировать экосистему ZCode (плагины/вьюверы/маркетплейсы) целиком:
  у нас уже есть своя форма (progressive skills, marketplace, commands, MCP, роли).
- Дешёвые и совместимые с A20 заимствования: фоновые задачи с уведомлением, no-progress
  стоп, truncated-write guard, `injectAgentsMd`/deny-list в ролях, preview в `ask_user`,
  плагин-пакеты как формат (не как UI), системные напоминания о todo.
- Не брать: workspace-MCP auto-connect (у нас строже), автопочинку JSON мутаций,
  shell-брокер (shell у нас запрещён T-32), viewer-панели (вне контракта поверхностей).

Детали — `PROPOSALS.md` / `proposals.json`.
