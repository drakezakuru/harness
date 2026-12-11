# Аудит харнессов 0.1.3.3 — opencode и flecten

**Слот:** `0.1.3.3` серии исследований `0.1.3.2`–`0.1.3.9`.
**База разбора:** `2f3ccc2` (`v0.1.3-work`), worktree
`/home/deck/.cache/sqwidix-study/0133/work`.
**Дата:** 2026-12-11.
**Правило серии:** код продукта не менялся; только документы и предложения.

| Харнесс | Репозиторий | Лицензия | Клон | Commit | Версия |
|---|---|---|---|---|---|
| opencode | `sst/opencode` (GitHub редиректит на `anomalyco/opencode`) | MIT | `/home/deck/.cache/harness-research-2026-12/opencode` | `dc5307426a86a0949beb8d55f6e8d5a5b9ebf59e` | `2.5.1` (2026-12-11) |
| flecten | `AnnenkovLabs/flecten` | **AGPL-3.0** | `/home/deck/.cache/harness-research-2026-12/flecten` | `735383702ad31e84dbb03e00e7b2e236fa0b03cb` (тег `v0.2.6`) | `0.2.6 Beta` (2026-12-11) |

> **flecten — AGPL-3.0: разбор только UX. Код не переносится, фрагменты не копируются.**
> Все предложения по flecten — собственные редизайны идей, а не порт кода. В
> `proposals.json` у них `license: "AGPL-3.0 (UX-only)"`, `source: "flecten v0.2.6 (UX)"`.

Материалы сравнения — `shots/` (наши машинные capture и выдержки из официальной
документации). Цифры в аудите — только из машинных источников: `--help`, файлов клона,
документации репозитория.

---

# 1. opencode (MIT)

## 1.1. Интерфейс

**Форма продукта.** Один общий фоновый сервер на пользователя плюс клиенты. Сервер владеет
сессиями, конфигурацией, интеграциями, правами и исполнением инструментов; TUI, `mini`,
веб-приложение, десктоп и ACP-клиент подключаются к нему. `--standalone` поднимает приватный
сервер, `--server <url>` подключает к конкретному. Источник: `services/site/src/docs/content/cli/index.mdx`.

**Основной TUI.** Полноэкранный интерфейс: домашний экран и экран сессии, вкладки сессий,
палитра команд (`Ctrl+P`), лидер-клавиша `Ctrl+X`, диалоги агента, модели, сессий, скиллов,
темы, MCP, настроек, воркспейсов, статуса, ошибок. Список компонентов:
`packages/tui/src/component/` (`dialog-agent.tsx`, `dialog-model.tsx`,
`dialog-session-list.tsx`, `dialog-skill.tsx`, `dialog-mcp.tsx`, `dialog-theme-list.tsx`,
`dialog-status.tsx`, `dialog-error-details.tsx` и др.). Маршруты: `home`, `session`
(`packages/tui/src/routes/`).

**Клавиатура и повседневные сценарии** (`cli/tui.mdx`):

- `Enter` отправляет; `Shift+Enter`/`Ctrl+Enter`/`Alt+Enter`/`Ctrl+J` — новая строка.
- Пока агент работает, `Enter` — steer активной сессии; `Ctrl+X`, затем `Enter` — очередь
  промпта на потом.
- `@` — поиск и прикрепление файла, можно `@src/auth.ts#20-45`.
- `!` в пустом промпте — shell-режим.
- `/` — слэш-команды; `/new`, `/sessions`, `/models`, `/agents`, `/undo`, `/redo`, `/editor`,
  `/btw <вопрос>` (боковой вопрос по контексту, не попадает в историю).
- `Ctrl+O` — недавние сессии и проекты; `Ctrl+N` — новый worktree; `Ctrl+Tab` — вкладки;
  `Ctrl+X W` — закрыть вкладку; `Ctrl+Shift+T` — вернуть.
- `Ctrl+X M` — модель, `F2` — цикл недавних моделей; `Ctrl+X A` — агент, `Shift+Tab` — цикл
  агентов.
- `Ctrl+X U` — undo, `Ctrl+X R` — redo; откат возвращает промпт в композер.
- `Ctrl+X E` — редактор `$VISUAL`/`$EDITOR`.

**Режимы build/plan.** Отдельного «переключателя режима» нет: это выбор агента.

- `build` — агент по умолчанию, `mode: primary`, описание «The default agent. Executes tools
  based on configured permissions», дополнительно разрешает `question`
  (`packages/core/src/plugin/agent.ts`).
- `plan` — `mode: primary`, read-only: `question: allow`, `edit: deny`, `edit: allow` только
  для `~/.opencode/plan/*` (`packages/core/src/plugin/plan.ts`). Инструкция агенту:
  обсуждать план прямо в разговоре, не создавать план-файлы без явной просьбы, писать их
  только в `~/.opencode/plan`, не менять другие файлы и не просить субагента об этом;
  оставаться в Plan mode, пока пользователь не переключит агента, и при просьбе реализовать
  изменения говорить, что нужно переключиться.
- Переключение — `/agents`, `Ctrl+X A` или `Shift+Tab`; в документации агенты описаны как
  «named assistant profile» с промптом, моделью, правами и режимом.
- В Plan mode shell-команды остаются под контролем прав (не запрещены жёстко), а правки
  запрещены. Это важное отличие от «плана только текстом»: план может исследовать проект
  чтением и командами, но не менять файлы.

**Скрытые агенты.** `compaction`, `title`, `summary` — `hidden: true`, не выбираются
пользователем; `title` и `summary` имеют `*: deny`, то есть не могут вызывать инструменты.

**Субагенты в интерфейсе.** `general` и `explore` — `mode: subagent`; `explore` имеет
отдельный системный промпт «file search specialist», запрет на запись/удаление/копирование и
read-only shell. Субагент всегда работает в фоне; родитель получает
`<background-result kind="subagent">`, когда ребёнок простаивает, и после каждого следующего
раунда работы.

**Share сессий.** В `2.5.1` публичных ссылок нет: changelog фиксирует «Remove the retired
session-sharing backend and unavailable `/share` command» (`CHANGELOG.md`, строка про
`#55716`). В конфиге остался ключ `share: manual|auto|disabled`, в таблице сессий — колонка
`share_url`, но рабочего механизма публикации в этом коммите нет. Считать «share» фичей
нельзя.

**LSP.** В `2.5.1` LSP заявлен конфигом (`packages/schema/src/config/lsp.ts`, настройки
проекта в `packages/app/src/settings/workspaces/project-lsp.ts`), но runtime в ядре нет:
в `packages/core/src/file-mutation.ts:191`, `tool/plugin/edit.ts:274`,
`tool/plugin/write.ts:31` стоят комментарии «TODO: Notify LSP and collect diagnostics after
LSP runtime exists». Документация прав отдельно отмечает: «`doom_loop` and `lsp` are not
current V2 Core permission actions». То есть в этом коммите LSP — интерфейсная заготовка,
а не работающая интеграция.

## 1.2. Функциональность

**Агенты и конфигурация.** Агент задаётся Markdown-файлом (`.opencode/agents/<name>.md`,
`~/.config/opencode/agents/`) или JSONC (`agents.<id>`). Поля: `description`, `mode`
(`primary|subagent|all`), `model` (`provider/model#variant`), `system`, `instructions`,
`permissions`, `steps`, `hidden`, `color`, `disabled`, `request`. Вложенный путь даёт ID
(`.opencode/agents/team/reviewer.md` → `team/reviewer`). Слияние: скаляры заменяются,
request-карты сливаются по ключам, правила прав добавляются. Источник: `agents.mdx`.

**Права — упорядоченные правила.** Каждое правило: `{action, resource, effect}`, где
`effect` — `allow|deny|ask`. Действует **последнее совпавшее** правило; если не совпало
ничего — `ask`. Действия: `read`, `edit`, `glob`, `grep`, `shell`, `subagent`, `skill`,
`question`, `webfetch`, `websearch`, `generate_image`, `external_directory`,
`<server>_<tool>` для MCP, `execute` для Code Mode. Ресурсы — путь, команда, URL, запрос,
ID скилла/агента. Поддерживаются `*` и `?`; пути нормализуются, на Windows сравнение
без регистра. Для shell паттерн `git status *` покрывает и `git status`, и
`git status --short`. Источник: `permissions.mdx`.

**Ответы на ask.** `once` — только текущий запрос; `always` — сохранить предложенные
инструментом паттерны как project-scoped `allow`; `reject` — отклонить и все другие
ожидающие запросы этой сессии. Сохранённые разрешения не перекрывают настроенный `deny`.
Инструменты сами предлагают паттерн: shell — префикс команды, webfetch — сайт
(`https://opencode.ai/*`), skills/subagents — свой ID.

**Политики.** `policies` могут жёстко запретить проверку после правил и сохранённых
разрешений; политика превращает `allow`/`ask` в `deny` и никогда не выдаёт доступ. Глобальные
и Console-политики перекрывают проектную конфигурацию. Это организационный слой, которого у
нас нет.

**Shell-сканер.** Проверка shell идёт через встроенный сканер Bash, Zsh, POSIX sh и
PowerShell. Команды, которые нельзя безопасно разобрать (битый синтаксис, `eval`), при
любом `deny`-правиле для shell падают с ошибкой сканера; иначе требуют одобрения всей
команды как одного ресурса `shell` и `external_directory: *`. Это честная попытка закрыть
обходы, но она признаёт: «Directory inference from command text is best effort».

**Инструменты.** По каталогу `packages/core/src/tool/plugin/`: `read`, `write`, `edit`,
`patch`, `glob`, `grep`, `shell`, `webfetch`, `websearch`, `skill`, `question`, `subagent`,
`todo`, `artifact`, `automation`, `cancel`, `cd`, `classify`, `codemode-agents`,
`codemode-worker`, `cross-session`, `env-secret`, `file-diff`, `image-generate`, `machine`,
`mcp-events`, `mcp-resource`, `opencode`, `session-interrupt`, `session-search`,
`video-generate`. Есть отдельный `classify` — быстрый классификатор для модели (predicate /
choice / score с вероятностями), но это инструмент модели, а не гейт исполнения.

**Вопросы пользователю.** Инструмент `question` принимает массив вопросов; форма
поддерживает `string` (в том числе со списком `options`), `number`, `integer`, `boolean`,
`multiselect`, `external`, условия `when` по предыдущим ответам, `custom` («Type your own
answer»), `multiple`. Ответы возвращаются модели строкой «User has answered your questions:
...». Источник: `tool/plugin/question.ts`, `packages/schema/src/form.ts`.

**Субагенты.** Инструмент `subagent`: `agent`, `description`, `prompt`, опциональные `model`
и `sessionID` (продолжить существующего ребёнка). Вызов возвращается сразу:
`status: "running"` и `sessionID`; родителю запрещено спать/поллить и дублировать работу.
Ребёнок стартует с чистым контекстом. Глубина ограничена
`experimental.subagent_depth`. Права: **«A custom subagent uses its own permissions, not a
subset of its parent's permissions»** (`agents.mdx`) — это слабее нашей модели пересечения
прав. Действие `subagent` в правилах родителя решает, каких агентов он может запускать.

**Провайдеры.** Каталог моделей из `models.dev`; `/connect`, `/models`; провайдеры
OpenCode Go, ChatGPT, Claude Agent, Google, Amazon Bedrock, Google Vertex, GitHub Copilot,
Ollama, кастомные OpenAI-совместимые. Варианты модели — `provider/model#variant` (например,
`#high`). Есть плагин контекстных caps для ChatGPT-подписок (500k/272k) и free-модели
OpenCode. Источник: `providers.mdx`, `models.mdx`.

**Конфигурация и инструкции.** `opencode.jsonc`, глобальный и проектный `.opencode`,
`AGENTS.md` от workspace до home (или до корня проекта), `CLAUDE.md` как fallback.
Вложенные `AGENTS.md` подгружаются по мере исследования проекта: чтение файла или листинг
каталога подтягивает инструкции между целью и workspace; повторное чтение обычно не
дублирует, но после компакции/отката может загрузить снова. Порядок сборки промпта:
системный промпт агента/провайдера → Code Mode guidance → MCP/reference/skill guidance →
AGENTS.md и configured instructions → дата/окружение → session-specific entries.
Источник: `instructions.mdx`.

**Скиллы.** `SKILL.md` в `.opencode/skills/<id>/`, глобально `~/.config/opencode/skills`,
совместимость `~/.claude/skills`, `~/.agents/skills`; проектные — от текущего каталога до
корня. Скилл рекламируется модели, тело загружается инструментом `skill` по требованию.
HTTP-каталоги с `index.json`; Console workspace может делиться скиллами. Источник:
`skills.mdx`.

**Плагины.** npm-пакеты, версии/диапазоны/git, локальные каталоги; автопоиск
`.opencode/plugins/*.ts|js`; включение/отключение по ID и wildcard, `-` отключает;
встроенные плагины; CLI `opencode plugin add|list|check|update|remove`; автообновление
пакетов, которые сами объявили, за чем следить; неудачное обновление оставляет прежнюю
версию. Два встроенных плагина (`opencode.config.policy`, `opencode.provider.opencode`)
нельзя отключить, чтобы репозиторий не выключил организационную политику. Источник:
`plugins.mdx`.

**MCP.** Локальные и удалённые серверы, пулинг соединений между проектами, OAuth,
таймауты, инструменты как `<server>_<tool>`, ресурсы `opencode_list_mcp_resources` /
`opencode_read_mcp_resource`. Источник: `mcp-servers.mdx`, `packages/core/src/mcp/`.

**Персистентность.** SQLite через drizzle: `session_v2`, `session_message`, `session_part`,
`session_inbox`, `instruction_entry`, `instruction_blob`, `instruction_state`, `blob`,
`blob_ref` (`packages/core/src/session/sql.ts`). Плюс журнал событий с последовательностью
(`packages/core/src/event/sql.ts`), blob-store, project/workspace. Сессия хранит стоимость,
токены (input/output/reasoning/cache read/cache write), agent, model, permission ruleset,
revert, summary diffs, время busy/idle/compacting/archived, `resume_attempts`. Это
полноценная БД, а не файл сессии.

**Снапшоты и undo.** Перед каждым шагом модели — снапшот, после успеха/ошибки — второй;
изменённые пути записываются в сообщение. Снапшоты best effort, требуют Git, покрывают
активный каталог сессии, untracked-файлы до 2 MiB, не покрывают ignored, файлы вне каталога,
git-метаданные и процессы. `/undo` откатывает разговор и файлы, `/redo` отменяет
подготовленный откат. Источник: `snapshots.mdx`.

**Компакция.** Авто-компакция по умолчанию включена; суммаризуется вся текущая беседа,
рядом сохраняются последние ~15 000 токенов. `keep.tokens`, `buffer` (`"15%"`, минимум 16k),
`background` (заранее писать summary), восстановление один раз, если провайдер отверг
запрос как слишком длинный. Ручная компакция через API; повторные запросы во время
ожидающей компакции сливаются. Источник: `compaction.mdx`.

**Headless и автоматизация.** `opencode run` (`--format json`, `--file`, `--agent`,
`--session`, `--continue`, `--auto`, `--archived`, `--model`); `mini` — минимальный
интерактивный интерфейс; `serve`; `acp` для Zed и других ACP-клиентов; `api` для вызова
серверных операций; `session`, `models`, `auth`, `mcp`, `plugin`, `stats`, `service`,
`debug`, `upgrade`, `uninstall`, `pair`, `reload`. В документации `cli/commands.mdx` — 17
разделов верхнего уровня.

## 1.3. Протокол действия

opencode **не использует протокол «один JSON-объект на шаг»**. Модель вызывает нативные
инструменты провайдера (tool calls) по JSON Schema; за шаг может быть несколько вызовов.
Слой `packages/ai/` нормализует провайдерские протоколы (OpenAI, Anthropic, Gemini,
Open Responses и др.) в общие события: `tool-call`, `tool-result`, `text`, `reasoning`,
`finish`. У вызова есть ID; результат несёт `content`, `metadata`, ошибку.

Каждый вызов проходит проверку прав: `Permission.invocation(context)` даёт
`{sessionID, agent, source: {type: "tool", messageID, id}}`; действие и ресурс вычисляет
инструмент. `allow` — исполнение, `deny` — `BlockedError`, `ask` — запрос клиенту и
ожидание `once|always|reject`. При отказе клиент может приложить feedback
(`CorrectedError`), и это уходит модели как обычный результат.

Code Mode: при включённом флаге модель может писать скрипт, который вызывает инструменты
через `execute`; вложенные вызовы наследуют политику, а `execute: deny` убирает Code Mode и
показывает инструменты напрямую.

Формы и вопросы — тоже инструмент: `question` создаёт `Form` с полями, ждёт ответа и
возвращает модели отформатированные ответы; отмена вопроса — не результат инструмента, а
типизированное исключение, чтобы не превращаться в «ответ модели».

Субагент — инструмент, который создаёт дочернюю сессию и сразу возвращает `sessionID`;
дальше взаимодействие идёт сообщениями `<background-result>`, а не блокирующим ожиданием.

## 1.4. Обработка ошибок

**Ретраи.** `packages/core/src/model-retry.ts`: 10 повторов, экспонента 2→10 с с джиттером,
`Retry-After` до 15 минут; отдельный бюджет на «нет сети до провайдера» — до 1 часа;
сертификатные ошибки не ретраятся; таймауты — максимум 3 повтора; одноразовые вызовы —
3 повтора и только если провайдер явно не запускал запрос. Подробный конспект —
`shots/opencode-error-handling.md`.

**Лимит шагов.** У агента `steps` — положительное число. На последнем шаге инструменты не
исполняются, модель получает текст «This is your last step: tools won't run. Reply with what
you did, what's left, and what to do next.» Это близко к нашему «финальному ходу», но у нас
финальный ход — следствие любого мягкого лимита, а у opencode — только `steps` агента.

**Лимит вывода.** При `stop reason: length` — отдельная инструкция не извиняться, не
повторяться и разбить оставшуюся работу на меньшие куски.

**Прерывание.** Инструмент `interrupt` останавливает сессию, её фоновые команды и детей
рекурсивно; сессия не может прервать себя или родителя. Это аккуратнее, чем просто
«отменить текущий вызов».

**Компакция как восстановление.** Если провайдер отверг запрос как слишком длинный,
авто-компакция срабатывает один раз и повторяет запрос; ручная компакция работает всегда.

**Пустые ответы.** Отдельного счётчика пустых ответов/ошибок протокола в просмотренном ядре
нет. Пустой текст не является ошибкой: ответ может быть вызовом инструмента. У нас пустой
финальный контент — `empty_final` и ошибка протокола; это осознанно более строгий режим.

**Падения и resume.** В сессии есть `resume_attempts`, `time_suspended`, `idle_outcome`;
событийный журнал и SQLite позволяют продолжить. Но отдельного «receipt» уровня нашего
`handoff` (кто владел попыткой, умер ли процесс, `died/unknown`) в документации не видно.

## 1.5. Что из opencode стоит изучать нам

1. **Plan как агент с правами, а не как отдельный движок.** Дешёвая реализация: роль
   `plan`, `edit: deny` везде, кроме одного каталога планов, плюс инструкция «не
   реализовывать, попросить переключиться».
2. **Упорядоченные правила прав** `{action, resource, effect}` с «последнее совпавшее
   побеждает» и `ask` по умолчанию. Это детерминированная база, которую можно поставить
   перед JEV, а не вместо него.
3. **Сохранённые разрешения** `once/always/reject` с project-scoped паттернами и запретом
   перекрывать `deny`.
4. **Фоновые субагенты** с уведомлением `<background-result>` и продолжением по `sessionID`.
5. **Последний шаг с текстовым ответом** и отдельная инструкция при обрыве по `length`.
6. **Плагины как расширение без форка**: npm/локальные, включение/отключение по ID,
   встроенные плагины, которые нельзя выключить.
7. **AGENTS.md-иерархия** с подгрузкой вложенных инструкций по мере исследования.

---

# 2. flecten v0.2.6 (AGPL-3.0, только UX)

> **AGPL-3.0: разбор UX, код не переносится.** Ниже — поведение и интерфейс, не код.
> Конспект с ссылками на файлы — `shots/flecten-ux-notes.md`.

## 2.1. Интерфейс

**Форма продукта.** Десктопное приложение (Electron + Svelte), не CLI. Верхний переключатель
`Agent | IDE`; левая панель: `New task`, `Search tasks`, `Twin`, `Dictionary`, `Modules`,
проект `atlas`; вкладки задачи: `Conversation`, `Changes`, `History`, `Terminal`,
`Worker activity 2`, `Side by side`. Композер с выбором модели, режима доступа, вложений,
`@`-упоминаний. Дизайн-стандарт (`design.md`) требует, чтобы экран отвечал на три вопроса:
«где я», «что происходит», «что я могу сделать сейчас»; активность — раскрываемая строка с
действием, числом шагов и временем; ошибки и блокировки видны даже в свёрнутом виде.

**Talker/Worker для пользователя.** Один чат, один композер, один «связный» агент. Talker
говорит от первого лица и не упоминает Worker/Talker/брифинги; карточки инструментов Worker
проецируются в ту же ленту `RunGroup`, внутренние инструменты (`worker`, `ask_talker`,
`criterion`, `context`) скрыты. Кнопки `Send`, `Queue`, `Stop Worker`, общий `Stop`,
отмена отдельной карточки.

**Интерактивные HTML-ответы.** В ответе два вида HTML: `<status>` для промежуточного
прогресса (1–3 компактных элемента, без `<style>/<script>` и больших таблиц) и
`<summary>`/`<complete>` для финального результата (закрытие завершает задачу). Внутри —
встроенный набор классов (`.lead`, `.stat-grid`, `.bars`, `.callout`, `.pill-row`, `.flow`,
`.timeline`, `.diagram`, таблицы с сортировкой, поиск по таблице, табы, disclosure, копирование)
и ссылки `flecten://settings/...`, `flecten://panel/...`, `flecten://file?path=...&line=...`.
Карточка рендерится в iframe с opaque origin, `sandbox="allow-scripts"`, без сети и
вложенных фреймов. Клики проверяются как настоящий жест; захваты — недоверенные данные.
Четыре ритма доставки: следующее сообщение, по кнопке, после первых кликов, после таймера.

**Субагенты.** Отдельных вкладок нет; роли `Explore`, `Implement`, `Review` запускаются
инструментом `task` и живут в общем рабочем дереве. Остановка родителя завершает `wait`, но
не убивает ребёнка.

**Twin.** 3D-персонаж в интерфейсе, отдельная панель с выученными чертами, цитатами и
расходом; может вклиниться в чат в первом лице пользователя. Для пользователя это выглядит
как «второе я»: наблюдает, тормозит слабую работу, аудитирует финальный ответ.

## 2.2. Функциональность

**Talker + Worker.** Две изолированные сессии, один интерфейс. Включение — «Separate
conversation from execution» в Settings > Models, применяется к новым чатам. Модели: основная,
отдельные Talker и Worker, роли субагентов, Vision. В dual-role чате выбор модели в композере
задаёт Worker; Talker берёт свою; не задан Worker — наследует основную, не задан Talker —
наследует Worker.

Инструмент `worker` — пять операций:

| Операция | Что делает |
|---|---|
| `start` | запускает асинхронный Worker с `task` (сжатый бриф) или `assignment`; возвращает управление сразу |
| `steer` | доставляет уточнение на следующей безопасной границе шага, не прерывая команду |
| `resume` | продолжает незавершённое задание с сохранёнными критериями и блокерами |
| `status` | текущая фаза и последний итог, без сырых логов |
| `stop` | отменяет Worker через `AbortSignal` |

Одновременно не больше одного Worker на чат; `start` при активном Worker отклоняется в
пользу `steer`. Talker имеет только чтение/поиск и `skill`; все изменения файлов и shell — у
Worker. `task` сохраняет последнюю дословную цитату пользователя в `userConstraints`;
`assignment` добавляет `acceptanceCriteria` (`tool_result` или `model_assertion`),
`expectedOutputs`, границы шагов.

**Приёмка.** Успешные результаты инструментов текущей ревизии привязываются к открытым
критериям; завершение с `tool_result`-критерием без успешного инструмента отклоняется.
Worker может вызвать `criterion`, чтобы посмотреть критерии, привязать конкретный вызов или
пометить пункт `blocked` (причина и следующее действие). Steering или `revise` Twin повышает
`revision` и переоткрывает критерии, чтобы устаревшие доказательства не считались. Talker не
может выдать финальное завершение, пока Worker или Twin review идут или критерии
`open`/`blocked`.

**Компакция.** Компактится только Worker, на естественных границах, через `context`
(`compact`/`complete`), с архивом сегмента в `.flecten/sessions/<chat>_worker/pages/`.
Talker всегда хранит полную историю. Прогресс Worker к Talker коалесцируется не чаще одного
автоматического пробуждения раз в 2.5 минуты (завершение — сразу).

**Субагенты.** `task` с `run/list/wait/stop`, дочерняя сессия с собственным журналом,
бюджетом и потолком 30 минут. Роли: `Explore` (12 ходов, 24k токенов), `Implement` (40, 96k),
`Review` (20, 48k); выход — JSON по схеме. Права ребёнка — строгое пересечение своих, родителя
и `allowedTools` активного скилла родителя; любой вызов, требующий интерактивного
подтверждения, у ребёнка сразу отклоняется.

**Twin.** Persona-профиль, импорт транскриптов 10 харнессов, до 50 000 сообщений, до 200
правил с цитатами и интенсивностью; read-only инструменты `read`, `grep`, `glob`,
`inspect_messages`; наблюдает, вклинивается как `actor: "twin"`, аудитирует summary; вопросы
Worker `ask` сначала уходят Twin; реальные approvals — за `PermissionEngine`. Нет фиксированных
потолков шагов/ревизий, но есть doom-loop guards. Хранение — `.flecten/twin.json`.

**Режимы доступа.** `agent` / `confirm` / `full` (`shared/access-mode.ts`):
`agent` — работа в workspace и одобренных каталогах под OS-песочницей; `confirm` — спрашивать
перед записью, shell и MCP; `full` — разрешить базовые категории и отключить OS-песочницу и
path guards, но `deny` и обязательные human checkpoints всё равно сильнее. Ответы на
approval: `allow_once`, `allow_session` (кэш на текущий чат, общий для Talker/Worker/
субагентов, не между чатами), `allow_always` (правило `external_path` с `pathPrefix`).
Защищённые пути: `.git`, `.flecten`, `.liquid`, `flecten.config.json`, `AGENTS.md`,
`secrets.json`, `.env*`, `~/.ssh`, `~/.aws`. Shell-одобрения привязаны к точным аргументам,
`cwd` и затронутым ресурсам, а не к префиксу команды. Деструктивные shell-команды ищет
отдельный лексер, не regex.

**Инструменты.** `memory`, `read`, `write`, `edit`, `apply_patch`, `todo`, `task`, `grep`,
`glob`, `ask`, `web_fetch`, `web_search`, `lsp`, `terminal`, `bash`, `jobs`, `done`, `skill`,
`tool_catalog`, `module`. Есть настоящий `lsp` (definition/references/hover/documentSymbol/
workspaceSymbol/implementation/diagnostics) с постоянными stdio-серверами и fallback на
`tsserver`. Есть `apply_patch` для patch-native моделей и `edit`/`write` для остальных.

**Память, модули, ревью.** `memory` — проектная память с цитатами, CAS-ревизиями, темами,
tombstone; `module` — сессионный шлюз модулей (инструкции, MCP/SDK-инструменты, хуки,
поверхности); вкладка «Код-ревью» — Single/Panel/Swarm (до 3 моделей, до 8 read-only
агентов), линзы, дедупликация, детерминированный скор, «так задумано», передача замечаний
агенту. Источники: `docs/TOOLS.md`, `docs/MEMORY.md`, `CHANGELOG.md` 0.2.5/0.2.6.

**Персистентность и крах.** Один общий очередь событий, `events.jsonl` с `fsync` до
публикации индекса; атомарные записи конфигов и очередей с `fsync` временного файла,
`rename` и `fsync` родительского каталога; IO-ошибки не маскируются под успех. Worker-события
в конвертах `worker.event`; `session.started.role` фиксирует архитектуру чата; после краха
незавершённый Worker помечается interrupted и shell-команды слепо не повторяются.

## 2.3. Протокол действия

Ядро — один интерфейс `HarnessService { send(command); subscribe(listener) }`. Все адаптеры
(сайдкар Electron, in-process тесты) — над ним. Транспорт сайдкара: NDJSON по stdin/stdout,
один JSON-объект на строку; команды на stdin, события и ответы на stdout, диагностика на
stderr. Любая команда может нести `requestId`; тогда приходит `response` с тем же ID и
`ok: true|false`. Без `requestId` ответа нет, ошибки валидации — событие `error` с
`invalid_input`. `run` и `hello` стримят события; `stop` с `requestId` подтверждает команду
и возвращает каноническое состояние. Ошибки проходят через `redact`. Источник:
`docs/PROTOCOL.md`.

Внутри прогона — нативные tool calls с JSON Schema; реестр валидирует Zod и делает до трёх
детерминированных ремонтов аргументов (битый JSON, алиасы полей, снятие `null`, парсинг
строковых массивов, коэрция чисел/булевых), с `repair_note` при успехе. Результат —
`ToolResult` с `ok`, `output`, `error`, `fullOutputPath`, `durationMs`, `provenance`, `data`,
notices, trailers. Выводы файлов/shell/web/MCP оборачиваются в `Untrusted data` с
provenance. HTML-сводки — отдельный протокол `<status>/<summary>/<complete>` плюс
`window.flectenSummary` / `data-deliver|data-capture|data-flush`; захваты уходят в контекст
как недоверенные данные, не как разрешения.

## 2.4. Обработка ошибок

- Ретраи только на структурированные транзиентные сбои (`ToolFailure`, сетевые коды,
  retryable HTTP), никогда по подстроке сообщения. Read-only — до 3 попыток; мутирующие —
  один раз по умолчанию (до 2 с явным `idempotencyKey`); permission/validation/timeout/abort
  не ретраятся. У каждого вызова `AbortSignal` и таймаут.
- `bash`: foreground timeout — `SIGTERM`, 1.5 с grace, затем `SIGKILL`; полный вывод
  стримится на диск, inline — до 2 MiB.
- `jobs`: `wait` до 30 минут, не убивает по таймауту.
- Крах: незавершённый Worker помечается interrupted, shell-команды не повторяются слепо.
- Doom-loop guards Twin: повторы символов/частиц/слов/предложений, осцилляции вызовов,
  повторные директивы, stalled output → `state: "exhausted"`.
- Approval fail-closed: молчание/истечение времени не считается согласием; pending approval
  подписан на изменения политики; `allow_session` восстанавливается только в том же чате и
  той же policy epoch.
- Twin: неудачный review-вызов не считается одобрением; новый ввод пользователя отменяет
  in-flight вердикты; stop отменяет review.
- Субагенты: aborts/token exhaustion/turn caps возвращают структурированный incomplete
  результат, а не молчаливый успех; вызов, требующий approval, у ребёнка сразу отклоняется.

## 2.5. Что из flecten стоит изучать нам (только UX)

1. **Разделение «разговор» и «исполнение»**: Talker не блокируется инструментами, Worker
   работает в фоне; пользователь может steer, queue, stop worker отдельно.
2. **Пять операций `worker`** (`start/steer/resume/status/stop`) — понятный и маленький
   контракт взаимодействия двух петель.
3. **Критерии приёмки с ревизиями**: `tool_result`-критерий без успешного инструмента
   отклоняет завершение; steering повышает ревизию и переоткрывает критерии.
4. **Интерактивные ответы**: `<status>`/`<summary>` с встроенным набором классов, sandboxed
   iframe, четыре ритма доставки, захваты как недоверенные данные. Для терминала напрямую не
   переносится, но идея «ответ — не стена текста, а управляемая карточка» полезна для web.
5. **Twin** — сильная, но тяжёлая идея: персона, цитаты, вклинивание в первом лице. Для нас
   рискованна и дублирует reviewer/arbiter; изучать, но не тащить.
6. **Структурированные вопросы** (`ask`: 1–6 вопросов, `header`, `options`, `multiple`,
   `allowCustom`, `background: true`) — дешёвый аналог HTML-карточек в терминале.

---

# 3. Аудит лишнего

Что Sqwidix тащит, а opencode и flecten обходятся без этого. Цифры — `wc -l` по
`harness/src/harness` на базе `2f3ccc2`; всего в пакете 108 модулей и ~35 700 строк.

| Группа модулей | Строк | Что делает | opencode | flecten | Вывод |
|---|---:|---|---|---|---|
| `sync_preview`, `sync_transport`, `upload_client`, `owner_client`, `parity_client`, `self_install`, `self_install_worker`, `server_runtime`, `server_children`, `server_model`, `server_tools`, `offline_worker`, `persistent_worker`, `desktop_contract`, `desktop_resources`, `desktop_workspace`, `handoff`, `sidecar` | ~9 036 | удалённый сервер, SSH/rsync-синхронизация, self-install, серверные задачи, desktop-API, handoff-квитанции, duplex-sidecar | только локальный фоновый сервер; SSH/rsync/self-install/desktop-API в CLI нет | десктоп-приложение без удалённого сервера | **Главный кандидат «не тащить в OSS-ядро»**: вынести в отдельный extra/плагин, оставить `run/chat/sessions` |
| `cycle`, `cycle_cli`, `cycle_export`, `cycle_protocol`, `snapshot`, `rollback`, `rewind`, `write_journal`, `diagnostics` | ~2 951 | блокировки `flock`, реестр циклов, at-least-once ledger, снапшоты, diff, rollback, rewind, экспорт | снапшот на шаг модели, best effort, Git-only, `/undo`/`/redo`; без реестра и ledger | shadow-Git чекпоинты файлов и shell, `/undo` | **Упростить по умолчанию**: снапшот на шаг + undo, `cycle` оставить опцией для не-Git и аудита |
| `review`, `reviewer`, `arbiter`, `review_cli` | ~911 | код разработчика, два отзыва клиентов, арбитр после 2 расхождений | нет | вкладка «Код-ревью»: Single/Panel/Swarm, линзы, скор | Не уникально; наш арбитр детерминирован, но вся группа — отдельный продукт |
| `jev` (+ мост classifier2api) | ~284 | локальный классификатор перед опасным действием, «почти-нет» 3 подряд, агрегаты | статические правила + человек; классификатора нет | `PermissionEngine` + Twin; классификатора нет | **Уникальная лишняя зависимость**: безопасность у конкурентов детерминирована; JEV оставить, но сделать необязательным в local |
| `check_catalog` + серверные presets/cleanup/revision | ~77 + сервер | 6 пресетов проверок с ревизиями, digest, cleanup | проверки через shell | Zero-Step Preflight, Shadow Verification, линзы ревью | Пресеты нужны, потому что у нас нет shell; серверные ревизии/cleanup — лишний слой |
| `skills_marketplace` | 308 | облачный реестр скиллов, install в 5 целей | скиллы + HTTP-каталоги, без install-маркетплейса | маркетплейс модулей | **Лишняя облачная зависимость**: достаточно локальных скиллов и HTTP-каталога |
| `surfaces` | 251 | контракт CLI/TUI/web/panel, тесты | нет | нет | Дёшево и полезно; не лишнее |
| `tui/*` | ~1 638 | линейный REPL со слэш-командами | полноэкранный TUI на десятки компонентов | десктоп | Мы впереди по простоте, отстаём по экранам; не лишнее |
| `loop` + `actions` + `limits` + `safety` | ~2 170 | цикл, таблица действий, бюджеты, режимы | нативные tool calls | нативные tool calls | Ядро, не лишнее |

**Состав CLI.** У нас 23 команды верхнего уровня (`sqwidix --help`): `review`, `cycle`,
`diagnostics`, `desktop-workspace`, `run`, `chat`, `surfaces`, `sync`, `sessions`, `handoff`,
`sidecar`, `server`, `self-install`, `parity`, `desktop-resources`, `execution-policy`, `plan`,
`doctor`, `init`, `status`, `cancel`, `skills`, `code-search`. У opencode в документации — 17
разделов (`run`, `mini`, `session`, `auth`, `models`, `mcp`, `plugin`, `stats`, `serve`, `pair`,
`service`, `reload`, `api`, `acp`, `debug`, `upgrade`, `uninstall`). Разница — почти целиком
remote/desktop/review/cycle-плоскость. Для сравнения: `sqwidix plan` — это **не** режим
планирования, а `plan ingest` план-доков в backlog (`shots/ours-plan-help.txt`); plan-режима
у нас нет.

**Наш JEV vs их подходы.** JEV — единственный из трёх, кто спрашивает отдельную модель перед
исполнением. opencode отвечает детерминированно (правило + человек), flecten — тоже
(`PermissionEngine` + человек, Twin — только UX-наблюдатель). Плюс JEV: ловит текстовые
формулировки, которые не покрыты regex, и даёт «почти-нет»-серию. Минус: ещё один сервис,
таймаут и источник ложных блоков. Вывод: не удалять (решение владельца), но в local-first
профиле разрешить явное `off` с предупреждением, как у конкурентов.

**Наш arbiter vs их подходы.** Арбитр после двух расхождений reviewer/implementer — наша
механика; у opencode нет ревью-подсистемы, у flecten есть вкладка ревью, но без арбитража
расхождений. Это не «лишнее» по функциям, но 911 строк на отдельный процесс — много для
ядра; кандидат на вынос в extra.

**Наш check_catalog vs их подходы.** У нас 6 управляемых пресетов (`pytest`, `typecheck`,
`test`, `build`, `git-status`, `git-diff`) с дедлайном до 600 с и cleanup keep до 100.
opencode запускает проверки через shell и права; flecten — через preflight/shadow verification
и линзы ревью. Наши пресеты — следствие отказа от shell (T-32), поэтому не лишние; лишний —
серверный слой ревизий/digest/cleanup, который нужен только remote-плоскости.

---

# 4. У нас лучше

Где Sqwidix впереди — с доказательством из нашего кода/документов.

1. **Одно JSON-действие на шаг и строгий счётчик ошибок протокола.** `actions.py` — единая
   таблица 20 действий, `validate()` отвергает неизвестное действие, лишние/недостающие
   параметры; `loop.parse_action` требует ровно один объект `{action, params}`, пустой
   финальный контент — `empty_final`; после 5 ошибок подряд — остановка
   (`MAX_PROTOCOL_ERRORS = 5`). У opencode и flecten нативные tool calls: гибче, но нет
   единого «контракта шага» и счётчика ошибок протокола. Наш протокол проще проверять и
   воспроизводить.

2. **JEV: решение о риске до исполнения, с калиброванной серией «почти-нет».** `jev.py`:
   блок при «нет» > 0.6; 0.4–0.6 — «почти-нет», 3 подряд на то же действие — блок; сбой
   моста блокирует опасное и пропускает обычное; агрегаты в `jev.log`. Ни opencode, ни
   flecten не имеют отдельного классификатора перед действием — только правила и человек.

3. **Права ребёнка — пересечение, а не своя политика.** `children.child_rights`: права
   ребёнка — пересечение роли и прав родителя, `spawn`/`wait_children`/`ask_user` у ребёнка
   отбираются; ребёнок не порождает детей. У opencode документация прямо говорит: «A custom
   subagent uses its own permissions, not a subset of its parent's permissions». Наша модель
   безопаснее по containment.

4. **Нет действия `shell` вообще.** T-32: `shell` отсутствует в таблице, конфиге и лимитах;
   неизвестное действие, включая `shell`, — ошибка протокола (`actions.py`, контракт §3).
   opencode несёт shell-сканер на 4 языка и признаёт, что вывод каталогов из текста —
   best effort; flecten несёт `bash`, `terminal`, `jobs` и process-tree monitor. У нас
   меньше поверхности атаки и меньше кода.

5. **Fail-closed бюджеты и `invalid_limit`.** Контракт §8: `nan`/`inf`/`bool`/нечисло в
   лимитах не отключают бюджет, а дают `deny`/`invalid_limit` до вызова модели; `bool` не
   считается лимитом; целые произвольной точности допустимы; `child_limits` берёт строгий
   минимум, а негодный лимит не подменяется родительским. У opencode лимит шагов — только
   `steps` агента; у flecten — ходы/токены на роль, но без нашей проверки нечисловых
   значений.

6. **Чекпоинт каждые 10 шагов, `--resume` и `handoff`-квитанции.** `session.checkpoint_every`,
   `checkpoint.json`, `handoff.jsonl`/`handoff.json`, статусы `died/unknown`, запрет
   возобновлять штатно завершённую сессию. opencode хранит `resume_attempts` в SQLite, но
   отдельной квитанции «кто владел попыткой и умер ли процесс» в документации нет; flecten
   помечает Worker interrupted, но без отдельного handoff-контракта.

7. **Контракт поверхностей с тестами.** `surfaces.py`: CLI/TUI — primary, web — optional и
   thin, panel — internal и вне OSS; `assert_harness_first`, `assert_surface_mix`,
   `assert_cli_exposes`, `assert_no_panel_in_oss_paths`; CLI-представление `sqwidix surfaces`.
   Ни opencode, ни flecten не фиксируют такую границу продукта.

8. **Централизованная редакция секретов.** `safety.redact` + `redaction-rules.json`
   применяются к наблюдениям, отчётам, MCP-выводу, вопросам и журналам; секреты не пишутся
   в отчёты и чекпоинты. У opencode есть `env-secret` и редакция ошибок; у flecten —
   provider-protection и `redact`; но у нас единое правило на все поверхности.

9. **Детерминированный арбитраж расхождений.** `arbiter.py`: после 2 расхождений
   reviewer/implementer — read-only foreground-арбитр с вердиктом
   `implementer|reviewer|split`, причиной и обязательным действием. У opencode нет ревью-
   подсистемы; у flecten ревью есть, но арбитража расхождений нет.

10. **Простая файловая сессия и отсутствие обязательной БД.** `session.jsonl`,
    `checkpoint.json`, `jev.log`, `artifacts/` — всё читается глазами и не требует SQLite.
    opencode несёт SQLite + drizzle + миграции + blob-store; flecten — events.jsonl + fsync +
    индексы. Наш формат дешевле в отладке и переносе.

---

# 5. Блокеры и ограничения аудита

- Код opencode/flecten не исполнялся, их CLI не устанавливался — только чтение.
- Живые прогоны моделей не делались; поведение «в бою» не проверялось.
- opencode — монорепо `2.5.1` (16 612 файлов, 375 MiB); разбор выборочный по ключевым
  путям, не построчный.
- flecten — AGPL-3.0; код читался только для понимания UX, фрагменты не переносились.
- Публичные share-ссылки opencode в `2.5.1` отсутствуют; раздел описывает только остатки
  конфига.
- LSP в opencode `2.5.1` — заготовка (TODO в коде), не работающая интеграция; это
  зафиксировано, чтобы не копировать маркетинговое впечатление.
