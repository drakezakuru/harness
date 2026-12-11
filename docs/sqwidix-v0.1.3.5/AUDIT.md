# Аудит харнессов 0.1.3.5 — Aider и Cline

**Слот:** `0.1.3.5` серии `0.1.3.2–0.1.3.9` → сборка `0.1.4.0`.
**База разбора:** `2f3ccc2` (ветка `v0.1.3-work`), worktree `harness-study/0.1.3.5-aider-cline`.
**Дата:** 2026-12-11.
**Метод:** только чтение. Клоны `--depth 1`, код и CLI харнессов **не исполнялись**, ничего не устанавливалось. Все цифры — из файлов клонов или официальной документации; места, где документация расходится с кодом, отмечены отдельно.

| Харнесс | Репозиторий | Лицензия | Commit SHA клона | Дата HEAD |
|---|---|---|---|---|
| Aider | `https://github.com/Aider-AI/aider` | Apache-2.0 | `5dc9490bb35f9729ef2c95d00a19ccd30c26339c` | 2026-05-22 |
| Cline | `https://github.com/cline/cline` | Apache-2.0 | `271201e0432e841a32e04ed4b00ee95d75cf7624` | 2026-12-09 |

Официальная документация, снятая в `shots/`: `aider.chat/docs/repomap.html`, `aider.chat/docs/git.html`, `docs.cline.bot/core-workflows/plan-and-act`, `docs.cline.bot/core-workflows/checkpoints`, `docs.cline.bot/customization/cline-rules`, `docs.cline.bot/features/auto-approve`.

**Границы аудита.** Слот не меняет код продукта. Ни одно предложение ниже не вводит лимит по токенам (A20): размер карты репозитория, компакции и бенчмарка регулируется временем, шагами и физическим окном контекста, а не «влезь в N КБ». Где Aider или Cline делают token-budget (repo map `--map-tokens`, auto-compact), это прямо помечено как «идея берётся без бюджетной части».

---

## 1. Aider

### 1.1. Интерфейс

**Один бинарь, один REPL.** `aider` — CLI-чат без TUI-фреймворка: prompt-toolkit + rich Markdown-стрим (`aider/mdstream.py`). Конфигурация — четыре равноправных способа: флаг, `.aider.conf.yml` (в `$HOME` или корне git-репо), переменная `AIDER_*`, `.env` (`aider/website/docs/config.md`).

**Режимы кодинга** задаются `edit_format` и моделью:

| Режим | Что делает | Где |
|---|---|---|
| `ask` | только отвечает, файлы не меняет | `aider/coders/ask_coder.py` |
| `code` (по умолчанию у модели) | правит файлы выбранным форматом | `aider/coders/base_coder.py` |
| `architect` | «архитектурная» модель пишет план, «редакторская» применяет | `aider/coders/architect_coder.py` |
| `help` | справка по самому aider | `aider/coders/help_coder.py` |
| `context` | собирает контекст, не правит | `aider/coders/context_coder.py` |

`--architect` включает архитектора; `--editor-model` и `--editor-edit-format` задают вторую модель/формат; `--weak-model` — дешёвая модель для commit-сообщений и суммаризации (`aider/args.py:172–206`). `--auto-accept-architect` по умолчанию `True` (в `ArchitectCoder.auto_accept_architect = False`, но `args.py` ставит `True`; фактическое поведение — подтверждение «Edit the files?» при `False`).

**Слэш-команды.** Автогенерация из методов `cmd_*` (`aider/commands.py:276`): `/model`, `/editor-model`, `/weak-model`, `/chat-mode`, `/models`, `/web`, `/commit`, `/lint`, `/clear`, `/reset`, `/tokens`, `/undo`, `/diff`, `/add`, `/drop`, `/git`, `/test`, `/run`, `/ls`, `/help`, `/ask`, `/code`, `/architect`, `/context`, `/voice`, `/map`, `/map-refresh`, `/settings`, `/load`, `/save`, `/editor`, `/edit`, `/think-tokens`, `/reasoning-effort`, `/copy-context`. Префикс `!` — прямой запуск shell-команды (`commands.py:312–315`).

**История чата.** `--restore-chat-history` восстанавливает прошлые сообщения при старте, `/save` и `/load` сохраняют/загружают историю в файл (`aider/args.py:284–292`, `commands.py:1465–1500`). Это история диалога, не состояние файлов и не resume прерванного запуска.

**Наблюдение за файлами (`--watch-files`).** `aider/watch.py` следит за изменениями, ищет комментарии вида `# ai ...`/`// ai ...`, добавляет файл в чат и запускает правку по `AI!` или вопрос по `AI?` (`watch.py:66–80`, `watch_prompts.py`). Лимит 1 MB на файл — технический фильтр чтения, не бюджет модели.

**Голос (`/voice`).** Запись с микрофона (`sounddevice`), конвертация (`pydub`), транскрипция через litellm; форматы `wav|mp3|webm` (`aider/voice.py`).

**`/tokens`.** Печатает разбивку системного промпта, repo map, файлов чата и истории, плюс стоимость (`commands.py:445`). `/map` печатает карту репозитория, `/map-refresh` сбрасывает кэш (`commands.py:1418–1430`).

**Телеметрия.** PostHog/Mixpanel, **opt-in**: UUID установки, 10 % установок получают вопрос (`analytics.PERCENT = 10`), `--analytics-disable` отключает навсегда, `--analytics`/`--no-analytics` — на сессию (`aider/analytics.py:14`, `aider/main.py:636–664`). Отправляются версия, ОС, модель (с редактированием имени), события команд; кода и промптов нет.

### 1.2. Функциональность

#### 1.2.1. Карта репозитория — главная идея слота

`aider/repomap.py` (867 строк) + `aider/repo.py`.

1. **Сбор символов.** tree-sitter + `grep_ast`: для каждого файла выполняются tags-запросы `name.definition.*` / `name.reference.*` из `aider/queries/**/*-tags.scm`; если язык даёт только defs (C++), refs добираются pygments-токенами (`repomap.py:296–390`). Результат кэшируется в SQLite (`diskcache`) в `.aider.tags.cache.v3/v4` по mtime; при ошибке SQLite — fallback в dict (`repomap.py:33–41`, `188–290`).
2. **Граф.** `networkx.MultiDiGraph`: узлы — файлы, рёбра — «файл A ссылается на символ, определённый в B», вес ребра:
   - `mentioned_idents` ×10;
   - snake/kebab/camel и длина ≥ 8 ×10;
   - имя с `_` ×0.1;
   - символ определён более чем в 5 файлах ×0.1;
   - если ссылается файл из чата ×50;
   - `sqrt(num_refs)` — чтобы частые имена не доминировали.
   Персонализация PageRank: файлы чата и упомянутые файлы/идентификаторы получают вес, остальные `1/num_nodes` (`repomap.py:392–520`).
3. **Ранжирование.** PageRank, затем ранг источника раздаётся по исходящим рёбрам; определения сортируются по накопленному рангу; файлы без тегов добавляются в конец (`repomap.py:520–600`).
4. **Рендер.** Для выбранных строк `TreeContext` печатает сигнатуры/определения с `⋮...` вместо тел, строки обрезаются до 100 символов (`repomap.py:720–800`).
5. **Бюджет.** `map_tokens=1024` по умолчанию (`repomap.py:48`). Если в чате нет файлов, целевой размер умножается на `map_mul_no_files=8` и ограничивается `context_window − 4096` (`repomap.py:120–135`). Дальше — бинарный поиск по числу тегов: рендерит дерево, считает токены, останавливается при ошибке < 15 % (`repomap.py:660–710`).
6. **Куда попадает.** `get_repo_messages()` вставляет карту как пару `user`/`assistant` сообщений **перед** сообщениями файлов чата (`base_coder.py:709–762`, `format_chat_chunks`). Есть три fallback-уровня: чат+остальное → весь репозиторий с подсказками → весь репозиторий без подсказок (`base_coder.py:709–747`).
7. **Кэш карты.** `refresh=auto`: карта кэшируется, если построение заняло > 1 c; иначе пересобирается (`repomap.py:600–640`).

**Оценка.** Это не «поиск», а **структурный обзор всего репозитория**, который модель видит до первого действия. Он решает ровно нашу проблему: агент не знает, какие файлы существуют, и начинает с дорогих `grep`. Наш `code_search.py` умеет AST+BM25 по запросу, но не даёт карту «что вообще есть».

#### 1.2.2. Авто-коммиты и git-интеграция

- При старте aider предлагает создать git-репо, если его нет; работает в существующем.
- **Dirty-commit:** перед правкой файла с незакоммиченными изменениями aider сначала коммитит их (`--dirty-commits`, по умолчанию `True`; `--no-auto-commits` выключает и dirty-commit — `base_coder.py:409–410`, `repo.py:2175–2245`).
- **Auto-commit:** после применённых правок `auto_commit()` вызывает `repo.commit(fnames=edited, aider_edits=True)` (`base_coder.py:1589–1595`, `2375–2395`). Сообщение генерирует **weak model** по диффу и истории чата, в стиле Conventional Commits; можно задать `--commit-prompt` (`repo.py:330–360`, docs/git.md).
- **Атрибуция:** `(aider)` в `GIT_AUTHOR_NAME`/`GIT_COMMITTER_NAME`; `Co-authored-by: aider (<model>) <aider@aider.chat>` по умолчанию (`--attribute-co-authored-by=True`); префикс `aider:` опционально (`repo.py:131–290`). Флага «aider wrote N %» в коде нет — это метрика из `HISTORY.md`, не механизм.
- **`/undo`:** откатывает **только последний коммит, сделанный aider в этой сессии**; отказывается, если коммит уже в `origin`, если у коммита > 1 родителя, если файл грязный, если файла не было в предыдущем коммите (`commands.py:553–655`). Это не snapshot и не rewind: правки вне git и коммиты пользователя не откатываются.
- **`/diff`:** diff с коммита перед последним сообщением до `HEAD` (`commands.py:657–700`).
- **`/commit`:** коммит всех грязных файлов с сообщением от weak model (`commands.py:337–354`).
- **Pre-commit hooks:** по умолчанию **пропускаются** (`--no-verify`); `--git-commit-verify` включает (`args.py:480–490`).
- Выключаемость: `--no-auto-commits`, `--no-dirty-commits`, `--no-git` (docs/git.md).

#### 1.2.3. Snapshots / чекпоинты

**Их нет.** В коде aider нет `snapshot`, `checkpoint`, `rewind` (grep по `aider/*.py` пуст). Единственный «откат» — `/undo` поверх git-коммитов, сделанных самим aider. Нет восстановления состояния файлов на произвольный шаг, нет истории вне git, нет «restore task only». `--restore-chat-history`/`/load` восстанавливают только сообщения диалога, не файлы.

#### 1.2.4. Lint/test-хуки

- `auto_lint=True` по умолчанию; `lint_edited()` прогоняет линтер по изменённым файлам; при ошибках спрашивает «Attempt to fix lint errors?» и делает отражение (`base_coder.py:1599–1614`, `1681–1697`).
- `auto_test=False` по умолчанию; `--test-cmd` задаёт команду, `--auto-test` включает прогон после правок; при ошибках — вопрос «Attempt to fix test errors?» (`base_coder.py:1616–1624`, `args.py:543–557`).
- `/lint` и `/test` — ручные версии; `/lint` может клонировать кодера и чинить ошибки отдельным проходом (`commands.py:356–410`).
- Линтер: Python — `basic_lint` + `compile` + `flake8 --select=E9,F821,...`; остальные языки — внешние команды `--lint-cmd "lang: cmd"` (`aider/linter.py:118–160`).

#### 1.2.5. Конфигурация и метаданные моделей

- `.aider.conf.yml` + env + `.env`; `.aiderignore` (pathspec, gitignore-синтаксис) и `--subtree-only` (`repo.py:500–590`).
- `ModelSettings` (dataclass) на модель: `edit_format`, `weak_model_name`, `use_repo_map`, `send_undo_reply`, `lazy`, `overeager`, `reminder`, `examples_as_sys_msg`, `extra_params`, `cache_control`, `use_system_prompt`, `use_temperature`, `streaming`, `editor_model_name`, `editor_edit_format`, `reasoning_tag`, `system_prompt_prefix`, `accepts_settings` (`aider/models.py:132–151`).
- Настройки грузятся из `aider/resources/model-settings.yml`, пользователь может добавить свой YAML (`--read-model-settings`), цены/окна — из litellm `model_prices_and_context_window.json` с кэшем 24 ч (`models.py:154–230`).
- `extra_params` мержатся в запрос (провайдерские поля), `reasoning_tag` вырезает reasoning из ответа (`base_coder.py:1986–1993`).
- `/models` показывает каталог и цены; `/settings` — текущие настройки.

#### 1.2.6. Бенчмарк-подход

- `benchmark/benchmark.py` + Docker: Exercism/polyglot упражнения (133 python в старом наборе, позже polyglot), каждый кейс — инструкция + стаб + unit-тесты; aider правит файл, запускает тесты, при провале отправляет модели **вторую попытку** с выводом тестов (первые 50 строк) (`aider/website/docs/benchmarks.md`, `benchmark/README.md`).
- Метрики: `pass_rate_1`, `pass_rate_2`, `percent_cases_well_formed`, `num_malformed_responses`, `lazy_comments`, `syntax_errors`, `exhausted_context_windows`, `test_timeouts`; результат — YAML-запись на прогон (`benchmark/README.md`).
- Отдельный «laziness benchmark»: 89 рефакторингов, измеряет «ленивые» комментарии; unified diff поднял GPT-4 Turbo с 20 % до 61 % (`docs/unified-diffs.md`).
- Изоляция: Docker обязателен, потому что LLM-код исполняется без ревью (`benchmark/README.md`).
- **Сравнение с нашим:** наш `checks/corpus.py` + `run_corpus.sh` даёт детерминированный машинный отчёт (exit-коды, `stop_reason`, `protocol_errors`, `artifact_passed`, `unknown_usage_calls`, health gate, санкционированный retry) — это строже по воспроизводимости. Но наши `CAN-01..03` — генерация артефактов, а не **правка существующего кода**; у Aider бенчмарк ровно про edit-existing-code.

### 1.3. Протокол действия

**Один ответ — один или несколько блоков правок, без JSON-схемы действий.** Aider не использует tool-calling как протокол (кроме `*-func` экспериментов, которые провалились на бенчмарке). Модель отвечает текстом, aider парсит его.

| Формат | Синтаксис | Применение |
|---|---|---|
| `whole` | полное содержимое файла в fenced-блоке, имя файла строкой выше | `wholefile_coder.py`; самый надёжный на бенчмарке |
| `diff` (SEARCH/REPLACE) | `path`, fence, `<<<<<<< SEARCH`, `=======`, `>>>>>>> REPLACE` | `editblock_coder.py`; основной для GPT-4 |
| `diff-fenced` | то же, но fence внутри блока | `editblock_fenced_coder.py` |
| `udiff` | unified diff `---/+++/@@` | `udiff_coder.py`; «flexi»-применение, частичные хунки |
| `udiff-simple` | упрощённый udiff | `udiff_simple.py` |
| `patch` | `*** Begin Patch` / `*** Update File` (OpenAI patch) | `patch_coder.py` |
| `editor-*` | архитектор + редактор | `editor_*_coder.py` |

**SEARCH/REPLACE-правила** (`editblock_prompts.py:120–175`): полный путь отдельной строкой, точное совпадение символов, первый матч, несколько маленьких блоков вместо одного большого, новые файлы — пустой SEARCH, перемещение — два блока (удалить+вставить), только файлы, добавленные в чат.

**Применение** (`editblock_coder.py:40–140`, `search_replace.py`):
1. точное совпадение;
2. совпадение с игнором ведущих пробелов (`replace_part_with_missing_leading_whitespace`);
3. срезание лишней пустой первой строки;
4. `...`-эллипсисы (`try_dotdotdots`);
5. fuzzy по edit distance **закомментирован** (`return` перед `replace_closest_edit_distance`) — то есть aider сознательно не делает «примерно».
6. Если блок не найден, но `REPLACE` уже есть в файле — сообщение «Are you sure you need this block?».
7. Если не найден — `ValueError` с `SearchReplaceNoExactMatch`, «Did you mean…» (похожие строки) и инструкцией «Don't re-send successful blocks; fix only failed ones» (`editblock_coder.py:80–125`).

**Цикл.** `send_message` → стрим ответа → `apply_updates()` (dry-run → prepare → apply) → auto-commit → lint → shell-команды из ответа (`suggest_shell_commands`) → test → отражение при ошибке. Отражателей не больше `max_reflections = 3` (`base_coder.py:101`, `924–945`). Финал — обычный текстовый ответ; отдельного `finish`-действия нет.

**Architect-протокол.** Архитектор получает запрос и карту/файлы, отвечает планом без полного кода; при подтверждении создаётся `editor_coder` с `map_tokens=0`, пустой историей и сообщением-планом; редактор применяет правки, его коммиты/стоимость возвращаются архитектору (`architect_coder.py:1–50`). Пользователь видит два ответа и вопрос «Edit the files?».

### 1.4. Обработка ошибок

| Ситуация | Поведение | Где |
|---|---|---|
| Ошибки провайдера | Классификация 24 исключений litellm в `ExInfo(name, retry, description)`; retry-флаг у connection/API/rate-limit/5xx/timeout; auth/bad-request/not-found/permission — без retry | `aider/exceptions.py:8–45` |
| Backoff | `retry_delay = 0.125`, удвоение до `RETRY_TIMEOUT = 60` c; затем сдаётся | `base_coder.py:1449–1487`, `models.py:26` |
| Таймаут запроса | `request_timeout = 600` c | `models.py:28` |
| Контекстное окно | `ContextWindowExceededError` → `exhausted=True`, показ `/tokens`-советов, без retry | `base_coder.py:1462–1466`, `1628–1680` |
| Обрыв по длине | `FinishReasonLength`: если модель поддерживает assistant prefill — продолжить с накопленным текстом; иначе считать exhausted | `base_coder.py:1478–1495` |
| Битый формат правки | `num_malformed_responses += 1`, сообщение об ошибке, `reflected_message`, до 3 отражений | `base_coder.py:2296–2335`, `924–945` |
| Ошибка git | Ловится `ANY_GIT_ERROR`, печатается, правки не применяются/коммит не создаётся | `base_coder.py:2318–2325` |
| Пустой ответ | Спецобработки нет: пустой текст → нет правок → цикл продолжается/завершается по вводу | `base_coder.py:1540–1590` |
| Ошибка линтера/теста | Спрашивает разрешение на исправление; при «да» — отражение, иначе продолжает | `base_coder.py:1599–1624` |
| Ctrl-C | Добавляет `^C KeyboardInterrupt` в историю и продолжает диалог | `base_coder.py:1570–1588` |

**Сильные стороны обработки:** честная таблица исключений, prefill при обрыве, точные сообщения «какие блоки уже применены», запрет fuzzy-применения. **Слабые:** нет предохранителя от повторяющихся одинаковых действий, нет учёта «пустой ответ», `/undo` не спасает правки вне git, а `--no-verify` по умолчанию обходит хуки.

---

## 2. Cline

### 2.1. Интерфейс

**Четыре поверхности:** VS Code/JetBrains-расширение (sidebar chat), Cline Desktop (Tauri), CLI (`cline`), SDK (`@cline/core`, `@cline/agents`, `@cline/llms`). Монорепо: `apps/vscode`, `apps/cli`, `apps/cline-hub`, `sdk/packages/{core,agents,llms,shared,ui}`.

**Главный экран — чат с панелью управления:**
- переключатель **Plan / Act**;
- модель и профиль (отдельные модели для Plan и Act — `docs/core-workflows/plan-and-act.mdx`);
- индикатор Checkpoint после каждого шага с кнопками **Compare / Restore** (`checkpoints.mdx`);
- панель Rules (иконка весов) и Skills;
- панель MCP Servers (локальные/удалённые, OAuth);
- History с поиском, сортировкой по цене/токенам/релевантности, избранным (`task-management.mdx`);
- Marketplace (Desktop): skills, MCP, plugins, категории (`usage/cline-desktop.mdx:180–210`).

**Ввод контекста:** `@/path/file`, `@/path/folder/` (папка целиком), drag&drop, «Add to Cline»/«Fix with Cline»/«Explain»/«Improve» из контекстного меню, «Add to Cline» из терминала, «Generate Commit Message» из Source Control (`working-with-files.mdx`). В multi-root — `@workspace-name:/path`.

**Слэш-команды:** `/newtask` (сжатый контекст в новую задачу), `/smol` (`/compact`) — сжатие текущей, `/newrule`, `/deep-planning`, `/reportbug`, плюс скиллы как `/skill-name` (`using-commands.mdx`).

**Plan/Act как UI-режим.** Plan — чтение, поиск, обсуждение; Act — правки и команды. История сохраняется при переключении. Модель может вызвать `switch_to_act_mode` (SDK/CLI), но в VS Code — только пользователь тумблером; промпт прямо запрещает считать исходную задачу одобрением плана (`sdk/packages/shared/src/prompt/cline.ts:22–45`).

### 2.2. Функциональность

#### 2.2.1. Plan/Act — не только промпт, но и жёсткий заслон

- **Промпт Plan Mode:** «explore, analyze, plan — not execute»; запрещены правки, destructive commands, установки; `run_commands` разрешён только для чтения (`cline.ts:28–40`).
- **Аппаратный заслон:** `command-guard.ts` разбирает `run_commands` и блокирует файло-изменяющие конструкции: `rm/mv/cp`, `sed -i`, redirect в файл вне `/tmp` (`%TEMP%`), git-команды, меняющие worktree, package installs; возвращает tool error с текстом «You are in PLAN MODE…» (`command-guard.ts:470–520`). Это важнее промпта: модель не может «забыть».
- **Инструменты Plan mode:** `editor`/`apply_patch` не предлагаются вообще (`docs/tools-reference/all-cline-tools.mdx`).
- **Разные модели:** настройка «Use different models for Plan and Act», при переключении модель меняется и восстанавливается (`plan-and-act.mdx`).
- **`/deep-planning`:** систематическое исследование → вопросы → `implementation_plan.md` → новая задача с шагами (`using-commands.mdx`).

#### 2.2.2. Чекпоинты

**Документация:** отдельный shadow-git репозиторий, коммит после **каждого tool use**, три режима восстановления (Files / Task Only / Files & Task), Compare через diff-viewer, чекпоинты живут между сессиями (`checkpoints.mdx`).

**Код SDK (актуальный путь):**
- `checkpoint-hooks.ts` создаёт снимок **один раз на пользовательский ход**, а не на каждый tool use: `beforeModel` выходит, если `iteration !== 1`; повторный запуск уже отчекпоинченного хода пропускается (`checkpoint-hooks.ts:678–720`). Это расхождение с документацией — важно для сравнения.
- Снимок — **stash-совместимый коммит** в репозитории проекта: `git stash create` + третий родитель для untracked-файлов; если worktree чист, но есть untracked — синтезируется commit-tree с двумя/тремя родителями (`checkpoint-hooks.ts:330–440`).
- Объект сохраняется под приватным ref `refs/cline/checkpoints/{sessionId}/{runCount}`, чтобы не мусорить `git stash list` и не дать GC удалить объект (`checkpoint-hooks.ts:620–650`).
- Для untracked-файлов используется отдельный `GIT_INDEX_FILE` в `~/.cline/data/checkpoint-scratch/<hash>`; кэш stat экономит пересчёт; каталог чистится через 14 дней (`checkpoint-hooks.ts:25–60`).
- Восстановление: `beginWorktreeRestoreTransaction` делает `git stash push --include-untracked`, уводит объект в приватный ref, затем restore; при ошибке — rollback; restore делает `git reset --hard` + `git clean -fd` (`checkpoint-restore.ts:36–140`). **Риск:** `git clean -fd` удаляет все неигнорируемые untracked-файлы, не только созданные агентом; транзакция спасает их в приватный ref, но только на время restore.
- `checkpoint-diff.ts` читает блобы батчем `git cat-file --batch`, ограничивает вывод 50 MB, не выпускает путь за пределы workspace (`checkpoint-diff.ts:20–80`).
- Legacy-расширение хранит чекпоинты в `{globalStorage}/checkpoints` (`utils/storage.ts:12`), отдельно от SDK-refs; миграция taskHistory туда ещё не сделана (`vscode-to-file-migration.ts:20–34`).

**Оценка.** Идея «снимок перед ходом + приватный ref + три режима restore» сильная. Реализация через git-историю пользователя и `git clean -fd` — рискованная; наша модель (write journal + snapshot + rewind) безопаснее, но у нас нет UI «Restore Task Only».

#### 2.2.3. `.clinerules` и иерархия правил

- Поддерживаются: `.clinerules/`, `.cline/rules/`, `.cursorrules`, `.windsurfrules`, `AGENTS.md`, `~/.agents/AGENTS.md` (`cline-rules.mdx`).
- Workspace + global объединяются; workspace побеждает при конфликте. Global: `~/Documents/Cline/Rules`, `~/.cline/rules`, `~/Cline/Rules`.
- Каждое правило можно включить/выключить; файлы без frontmatter активны всегда.
- **Условные правила:** YAML frontmatter `paths: [glob...]`; активируются по упоминаниям в сообщении, открытым вкладкам, видимым файлам, редактируемым файлам и pending-операциям. `paths: []` — никогда; невалидный YAML — **fail-open** (правило грузится сырым) (`cline-rules.mdx`, «Invalid YAML»).
- Вставка в промпт: `responses.ts:clineRulesLocalDirectoryInstructions` и т.п.; глобальные и локальные — разными блоками; `AGENTS.md` — рекурсивно по каталогам с указанием применять только релевантные (`responses.ts:300–340`).
- **Хуки:** `.clinerules/hooks` — скрипты; грузятся только из trusted-папок (`core/storage/disk.ts:340–365`).
- `.clineignore` — **депрекейтится**: «never designed to prevent access», удаляется как ложная безопасность (`docs/resources/deprecations.mdx:19–30`).

#### 2.2.4. Auto-approval

- Категории: read project files, read all files, edit project files, edit all files, execute safe commands, execute all commands, use browser, use MCP, notifications (`auto-approve.mdx`).
- «All files» только расширяет базовый тумблер; если базовый off — внешние файлы всё равно нельзя.
- Команды не по фиксированному allowlist: **модель сама ставит `requires_approval`** по команде и аргументам; примеры safe — build/test/git status/ls; approval — install, rm -rf, mv, sed -i (`auto-approve.mdx`).
- **YOLO mode** — авто-одобрение всего, включая переходы режимов; без подтверждения (`auto-approve.mdx`, «YOLO Mode»).
- **Факт из кода:** `DEFAULT_AUTO_APPROVAL_SETTINGS` в `apps/vscode/src/shared/AutoApprovalSettings.ts:28–45` имеет `editFiles: true`, `editFilesExternally: true`, `executeAllCommands: true`, `useBrowser: true`, `useMcp: true`, `readFiles: true`, `executeSafeCommands: false`. То есть дефолт близок к «одобрять всё», вопреки рекомендации в документации «оставьте правки выключенными». Это надо считать предупреждением, а не образцом.

#### 2.2.5. Инструменты

| Слой | Инструменты |
|---|---|
| ClineCore/SDK | `read_files`, `search_codebase`, `run_commands`, `fetch_web_content`, `apply_patch`, `editor`, `skills`, `ask_question`, `submit_and_exit` (`all-cline-tools.mdx`) |
| Legacy XML | `read_file`, `write_to_file`, `replace_in_file`, `execute_command`, `browser_action`, `list_files`, `search_files`, `ask_followup_question`, `attempt_completion`, `plan_mode_respond`, `new_task`, `use_mcp_tool`, `access_mcp_resource` (`responses.ts`, `shared/tools.ts`) |
| MCP | локальные stdio, удалённые streamable HTTP/SSE, OAuth, `autoApprove` per tool, CLI-wizard `cline mcp` (`mcp-overview.mdx`) |
| Custom tools | плагины SDK/CLI, `createTool`; в VS Code/JetBrains пока нет (`all-cline-tools.mdx`) |

- `editor` или `apply_patch` — **никогда оба**; по умолчанию `apply_patch` для GPT/Codex/OpenAI-native, `editor` для остальных; Plan — ни одного (`all-cline-tools.mdx`).
- `run_commands` в SDK идёт через subprocess-sandbox (`runtime/tools/subprocess-sandbox.ts`) и `tool-approval.ts`; в VS Code — через terminal manager.
- Browser: встроенный browser-use (legacy) / `fetch_web_content` (SDK).
- MCP marketplace: Desktop — каталог skills/MCP/plugins; установка из UI, без видимого хеша/подписи в документации.

#### 2.2.6. Контекст-менеджмент

- **Auto-compact:** при приближении к окну — суммаризация с сохранением технических деталей, замена истории, продолжение; стоимость как обычный tool call; для не-поддерживаемых моделей — rule-based truncation (`auto-compact.mdx`).
- **Agentic compaction** (`sdk/packages/core/src/extensions/context/agentic-compaction.ts`): находит cut index по `preserveRecentTokens`, суммирует старые сообщения, сохраняет предыдущую summary и «сворачивает» только новые, извлекает file ops (`extractFileOps`), строит summary с секцией файлов (`ensureFilesSection`), учитывает бюджет summary-модели (`buildBudgetProjection`, `resolveProviderMaxInputTokens`).
- **Basic compaction** (`basic-compaction.ts`): механическая, сохраняет 3 последних assistant-текста, summary tool-activity, user-run span; используется как fallback.
- `/smol` вызывает реальную компакцию, а не отправляет текст модели (`core/controller/slash/condense.ts`).
- `/newtask` — «developer handoff»: план, сделанное, файлы, следующие шаги в новую задачу.
- **Focus Chain** (todo-лист) — **депрекейтнут**: «no longer providing enough additional benefit», замены нет (`docs/resources/deprecations.mdx:42–46`). Не копировать.
- `@`-упоминания и папки целиком; изображения/PDF/CSV/Excel — вложения.
- Truncation notice и duplicate-file-read notice (`responses.ts:10–18`).

#### 2.2.7. Провайдеры, история, телеметрия, trust

- Провайдеры: Anthropic, OpenAI, OpenRouter, Gemini, Bedrock, Vertex, DeepSeek, Qwen, ZAI, MiniMax, Mistral, Groq, Cerebras, Together, Fireworks, Requesty, VS Code Language Model API и ещё 30+ (`docs/provider-config/*`). Cline Provider/ClinePass — собственный шлюз с кредитами/подпиской.
- История задач: каждая задача — каталог, полная история, токены/стоимость/время, resume после перезапуска, поиск по промптам/ответам/коду/именам файлов, сортировки, избранное (`task-management.mdx`).
- Телеметрия: **включена по умолчанию** во всех продуктах; события — инструменты, задачи, переключения Plan/Act, ошибки, токены, модель, ОС; код/промпты не отправляются, кроме запросов к Cline/ClinePass; отключение — тумблер, `telemetryOptOut`, `DO_NOT_TRACK`, `CLINE_TELEMETRY_DISABLED`; в VS Code также уважается телеметрия редактора (`monitoring/telemetry.mdx`).
- Workspace trust: сессия не стартует в недоверенной папке; хуки из недоверенных папок не грузятся; `trustCurrentWorkspace` добавляет папку в allow-list, клик после смены папки игнорируется (`SdkController.ts:1547–1565`, `vscode-session-host.ts:142`, `disk.ts:353`).

### 2.3. Протокол действия

**Два протокола в одном продукте:**

1. **SDK/ClineCore — native tool calls** через AI SDK: JSON-схема инструмента, стрим частей, `tool-call`/`tool-result`, `submit_and_exit` как финал. Один ответ может содержать несколько вызовов; промпт Act прямо требует батчить независимые чтения/поиски/правки в одном ответе (`sdk/packages/shared/src/prompt/system/act.ts:1–36`).
2. **Legacy VS Code — XML-теги:** `<read_file><path>…</path></read_file>`, `<replace_in_file><diff>…</diff></replace_in_file>`; исторически **один tool за сообщение** (`responses.ts:toolAlreadyUsed`), позже появилась поддержка нескольких; парсер строгий к маркерам (`------- SEARCH>` невалиден).

**Правки:**
- `write_to_file` — полное содержимое; при пустом `content` — специализированная ошибка с прогрессивной подсказкой (`responses.ts:writeToFileMissingContentError`).
- `replace_in_file` — SEARCH/REPLACE-блоки; при ошибке файл **возвращается к исходному состоянию** и модель получает полный текст + совет «меньше блоков, до 5 за раз; после 3 ошибок можно fallback на write_to_file» (`responses.ts:diffError`).
- `apply_patch` — патч/дифф; `editor` — структурные правки (old_text/new_text/insert_line) (`extensions/tools/executors/editor.ts`).
- `plan_mode_respond` — ответ в Plan mode; `switch_to_act_mode` — переход (SDK/CLI), с запретом вызывать в том же ходе, где представлен план (`cline.ts:40–45`).
- `attempt_completion`/`submit_and_exit` — финал с результатом; `ask_followup_question` — вопрос; `new_task` — новая задача с контекстом.

**Цикл:** пользовательский ход → сбор контекста (rules, mentions, workspace info) → модель → tool approval (auto или человек) → исполнение → результат как tool message → чекпоинт (в SDK — на старте хода) → следующий ход. Останов — `submit_and_exit`, mistake limit, отмена пользователем.

**Что видит пользователь:** каждый tool-call раскрывается в чате, diff-превью перед Approve/Reject, чекпоинт-маркер, стоимость/токены в заголовке, индикатор фазы (streaming/tool).

### 2.4. Обработка ошибок

| Ситуация | Поведение | Где |
|---|---|---|
| Пустой ответ модели | Middleware `retry-empty-response`: до 3 попыток, задержка 250 ms; попытка **буферизуется до первого output part**, пустые попытки выбрасываются, их usage агрегируется в финальный finish | `sdk/packages/llms/src/providers/middleware/retry-empty-response.ts:1–120`, `280–460` |
| Обрыв сети до первого байта | Retry с 2 s → 4 s (экспонента), коды `UND_ERR_SOCKET`, `UND_ERR_BODY_TIMEOUT`, `ECONNRESET`, `EPIPE`, `ETIMEDOUT`, `ConnectionClosed`; после первого output — **не** retry | там же |
| Обрыв после начала контента | Пробрасывается как ошибка (нельзя дедуплицировать уже отданный текст) | там же |
| Ошибка авторизации | Один auth-retry, если хост умеет обновить токен; иначе терминальная ошибка | `runtime/orchestration/session-runtime-orchestrator.ts:861–890` |
| Битый tool-call JSON | В SDK — AI SDK/provider validation; в legacy XML — `missingToolParameterError`, `noToolsUsed`, повтор с напоминанием формата | `responses.ts:32–50` |
| Одинаковые вызовы подряд | `repeatedToolCall`: «called N times consecutively with identical arguments… use a different tool» | `responses.ts:repeatedToolCall` |
| Серия ошибок | `ConsecutiveMistakeLimit` → run останавливается, сообщение «Cline ran into N errors in a row… Send a message to continue»; сессия resumable | `sdk/sdk-interaction-coordinator.ts:90–120` |
| Ошибка правки | Файл откатывается, полный текст в ответе, совет уменьшить число блоков, fallback write после 3 ошибок | `responses.ts:diffError` |
| Внешнее изменение файла | `fileContextWarning`: «CRITICAL FILE STATE ALERT… re-read before editing» | `responses.ts:fileContextWarning` |
| Сбой чекпоинта | Fallback на HEAD-коммит; если и он не удался — `skipped`, телеметрия `checkpoint.snapshot` | `checkpoint-hooks.ts:580–660` |
| Недоверенная папка | Сессия не стартует, ошибка «not a trusted folder»; хуки не грузятся | `vscode-session-host.ts:142`, `disk.ts:353` |
| Ошибка restore | Транзакция: stash → приватный ref → rollback при сбое; `git clean -fd` в restore | `checkpoint-restore.ts:36–140` |

**Сильные стороны:** буферизация до первого part (не отдаёт полу-ответ), агрегация usage пустых попыток, mistake limit с resumable-сессией, откат файла при ошибке правки, детект внешних изменений. **Слабые:** fail-open YAML правил, телеметрия по умолчанию, дефолтный auto-approve почти на всё, `git clean -fd` в restore, документация чекпоинтов расходится с SDK-кодом (per-tool vs per-turn).

---

## 3. Сводное сравнение с Sqwidix

| Область | Aider | Cline | У нас |
|---|---|---|---|
| Карта репозитория | tree-sitter + PageRank + token-budget 1k | нет (search_codebase + mentions) | `code_search.py`: AST+BM25 по запросу, без карты |
| Протокол правок | whole / SEARCH-REPLACE / udiff / patch | editor / apply_patch / XML replace_in_file | `write` целым файлом + `expected_digest`; нет частичных правок |
| Авто-коммиты | по умолчанию, weak-model сообщение, атрибуция | нет (пользователь коммитит сам) | нет git-интеграции; snapshot/write journal |
| Чекпоинты | нет (только `/undo` своих коммитов) | stash + private refs, 3 режима restore | `snapshot.py` + `write_journal.py` + `rewind.py` (hmac, target-bound) |
| Plan/Act | architect-режим (2 модели), без жёсткого read-only | жёсткий Plan mode + command-guard + 2 модели | `careful` (подтверждения), stages, `ask_user`, `plan ingest`; нет read-only фазы |
| Правила | `.aider.conf.yml`, `.aiderignore` | `.clinerules` + AGENTS.md + conditional paths + toggles | AGENTS.md, `.harness/commands/*.md` с sha256 trust, skills progressive |
| Approvals | `--yes-always` + confirm | категории auto-approve + YOLO + модель ставит `requires_approval` | JEV-классификатор + fail-closed опасных; read_only/ask/full |
| Контекст | repo map + `/tokens` | auto-compact + agentic summary + `/smol` + `/newtask` | compaction.py (механическая) + keep-5 + artifact offload |
| Ошибки | litellm-таблица, backoff, prefill, 3 отражения | empty-retry, network-retry, mistake limit, repeated call | retry/backoff/Retry-After, stream_truncated, 5 protocol errors, handoff |
| Бенчмарк | Docker + Exercism/polyglot, pass@1/2 | evals/ (в репо), без публичной методологии | `checks/corpus.py` + `run_corpus.sh`, CAN-01..03, машинный отчёт |
| Телеметрия | opt-in 10 % | on by default, opt-out | нет |
| Лицензия | Apache-2.0 | Apache-2.0 | — |

---

## 4. Аудит лишнего

Что Sqwidix тащит, а Aider и Cline обходятся без этого. Список конкретный, по модулям и CLI-командам; вердикт — предложение, не решение.

| Что у нас | Где | Есть ли у Aider/Cline | Вердикт |
|---|---|---|---|
| JEV-классификатор перед каждым опасным действием | `harness/src/harness/jev.py`, `loop.py`, `docs/harness/КОНТРАКТ-ПОВЕДЕНИЯ.md §4` | **Нет.** Aider — `confirm_ask`, Cline — модель ставит `requires_approval` + auto-approve | Оставить: это наш главный safety-дифференциатор; но пороги/агрегаты можно упростить |
| Арбитр при двух разногласиях ревьюера и исполнителя | `harness/src/harness/arbiter.py` | **Нет** ни у кого | Оставить для `review`, не тащить в обычный `run` |
| Распределённый планировщик (leases, worktree, pull, scaling) | `harness/src/harness/distributed/` (15 файлов), gate | **Нет вообще** | Не удалять, но держать вне OSS-ядра/CLI по умолчанию; Aider/Cline доказывают, что для single-user харнесса это не нужно |
| Серверный режим, owner-client, sync/upload/rsync, self-install | `server*.py`, `owner_client.py`, `sync_*.py`, `self_install*.py`, CLI `server`, `sync`, `self-install` | **Нет** | Оставить как отдельный продукт-слой; в core-профиле не включать |
| Панель/fleet view, finance, keys | `surfaces.py` (panel internal), CLI `execution-policy`, `desktop-resources` | **Нет** | Панель уже помечена internal/вне OSS — правильно; не тащить в 0.1.4.0 |
| `parity`-клиент и parity-тесты порта | `parity_client.py`, `tests/test_*parity*` | **Нет** | Оставить: дешёвый тест, ловит класс бага «обёртка без метода» |
| 181 тестовый файл на 108 модулей | `harness/tests/` | Aider ~80 py-файлов, Cline 642 ts-core (с тестами) | Не сокращать ради цифры; но тесты distributed/server можно вынести в отдельный маркер |
| 23 top-level CLI-команды | `sqwidix --help` (см. `shots/ours-help.txt`) | Aider — 1 команда + слэш; Cline — расширение + `cline` CLI | Сгруппировать help: core (`run/chat/sessions/handoff/doctor/init/status/cancel/code-search/skills`) vs server/desktop; сейчас 23 команды в одном списке |
| `cycle`/`desktop-workspace`/`diagnostics`/`sidecar` | CLI | **Нет** | Оставить, но скрыть из основного help (argparse `help=SUPPRESS` или отдельная группа) |
| `execution-policy` (desktop settings JSON) | `execution_policy.py` | **Нет**; Cline хранит настройки в UI | Это не харнесс-политика, а desktop-контракт; переименовать/вынести, чтобы не путать с approvals |
| `stage_start`/`stage_finish`/`ask_user` | `stages.py`, `actions.py` | У Cline — todo/focus chain (deprecated), у Aider — нет | Оставить: это наш Plan-артефакт, дешевле UI-режима |
| `plan ingest` | `plan_ingest.py` | **Нет** | Оставить: уникальная вещь, детерминированная |
| MCP stdio + allowlist | `mcp.py`, `mcp_stdio.py` | Cline — MCP с авто-установкой; Aider — нет | Наш вариант строже (allowlist, 16 KB output, no HTTP run); оставить |
| Skills marketplace + progressive index | `skills_marketplace.py`, `skills_progressive.py` | Cline — marketplace + skills; Aider — нет | Оставить; у нас sha256/network gate, это лучше |
| Voice/watch | — | Aider — есть; Cline — voice в Desktop | **Не тащить**: не наша поверхность, дублирует ОС-инструменты |

**Вывод по лишнему.** Aider и Cline обходятся без JEV, арбитра, распределённого планировщика, серверного/owner-слоя и панели. Это не значит «удалить»: часть — дифференциатор SwarmDeck. Но в `0.1.4.0` нельзя добавлять новые серверные/панельные функции; бюджет сложности лучше потратить на карту репозитория, частичные правки, Plan-фазу и чекпоинты.

---

## 5. У нас лучше

Каждый пункт — с доказательством из нашего кода/документов.

1. **Жёсткий протокол одного действия.** У нас ответ модели — ровно один JSON `action/params`, схема проверяется до исполнения, неизвестное действие — `ProtocolError`, 5 подряд — остановка (`harness/src/harness/actions.py:34–98`, `loop.py`, `КОНТРАКТ §2–3`). У Aider свободный текст с SEARCH/REPLACE (битый блок — отражение), у Cline два протокола (XML и native tool calls) и расхождения между ними. Наш протокол предсказуемее для слабых моделей и для аудита.
2. **JEV fail-closed.** При недоступном мосте опасное действие блокируется, обычное — проходит (`КОНТРАКТ §4`, `jev.py`). У Cline безопасность команды определяет **сама модель** флагом `requires_approval`, а дефолтный auto-approve включает правки/команды/браузер/MCP (`AutoApprovalSettings.ts:28–45`). У Aider — только `confirm_ask` и `--yes-always`. Наша модель угроз сильнее.
3. **Rewind/снимки без git-истории пользователя.** `snapshot.py` снимает pre-write манифест и блобы, исключая секреты/VCS/симлинки/hardlinks, с лимитами 512 MiB/5000 файлов и retention 5 циклов/7 дней; `write_journal.py` пишет before/after sha; `rewind.py` проверяет hmac, целостность истории и отказывается откатываться при внешней правке (`rewind.py:1–80`). Cline делает `git stash`/`refs/cline/...` и `git clean -fd` в restore (`checkpoint-restore.ts`), Aider вообще не имеет snapshot. Наш подход не трогает git-историю и обнаруживает расхождение.
4. **Терминальный handoff даже после SIGKILL.** `handoff.py` хранит attempt-файл под блокировкой, следующий читатель закрывает попытку как `died/unknown`, `handoff.jsonl` append-only, `handoff.json` — статус корня (`handoff.py:1–80`, README §handoff). У Aider нет resume прерванного запуска (только restore chat history), у Cline resume есть, но статус зависит от task history и checkpoint. Наш контракт явно разделяет «квитанция» и «сверка действий».
5. **Anti-lazy как версионированный контракт.** `anti_lazy.py` — `anti-lazy-v1`, вставляется в системный промпт и Roy-преамбулы, запрещает «дальше можно сделать», заглушки, молчаливое сокращение объёма, требует DONE/PARTIAL/BLOCKED с доказательством. У Cline Focus Chain (todo) депрекейтнут, у Aider есть benchmark «laziness», но нет runtime-контракта. Наш anti_lazy проверяем тестами и виден в отчёте.
6. **Доверие к проектным командам по sha256.** `commands.py` грузит `.harness/commands/*.md` только с совпадающим sha256, запрещает inline shell, сужает `max_permission`, проверяет роль (`commands.py:40–105`). У Cline правила `.clinerules` не хешируются, невалидный YAML **fail-open**, `.clineignore` признан ложной безопасностью. У нас fail-closed и явный trust.
7. **Бенчмарк с машинным отчётом и health gate.** `checks/run_corpus.sh` + `corpus.py` фиксируют SHA, профили, `stop_reason`, `protocol_errors`, `artifact_passed`, `unknown_usage_calls`, делают health gate до траты токенов и санкционированный retry в отдельный каталог (`BENCHMARK-CORPUS.md`). Aider-бенчмарк требует Docker и исполняет недоверенный код, результат — YAML; Cline evals не имеют публичной методологии в docs. Наш отчёт воспроизводимее.
8. **Нет телеметрии.** У нас нет ни одного модуля отправки аналитики (grep `posthog|mixpanel|telemetry` по `harness/src` пуст). Aider отправляет opt-in 10 %, Cline — on by default с идентификатором устройства (`analytics.py`, `monitoring/telemetry.mdx`). Для приватного харнесса это преимущество, а не «недоделка».
9. **Сетевой гейт и секреты.** `network_gate.py` блокирует metadata-IP, private/link-local, DNS-rebinding, redirect-цепочки; `secret_paths.py` — fail-closed список секретов; `tools.py` вырезает секреты и оборачивает внешний контент в `<untrusted_content>`. У Aider `.aiderignore` — только контекст, у Cline `.clineignore` депрекейтится. Наш слой безопасности глубже.

---

## 6. Что сознательно не копируем

| Идея | Откуда | Почему нет |
|---|---|---|
| Repo map с token-budget (`--map-tokens`) | Aider | A20: не ограничиваем модель токенами. Берём ранжирование, но без бюджетной обрезки: карта — инструмент/артефакт, размер регулируется шагами/временем и существующим artifact offload |
| Модель сама ставит `requires_approval` | Cline | Доверять модели в вопросе «опасна ли команда» — слабее JEV; у нас к тому же нет shell (T-32) |
| YOLO mode / auto-approve по умолчанию | Cline | Противоречит нашей модели approvals и B-запретам; дефолт Cline фактически одобряет правки/команды/браузер/MCP |
| `.clineignore` | Cline | Депрекейтнут как ложная безопасность; у нас `secret_paths` + граница workspace |
| Focus Chain / todo-лист | Cline | Депрекейтнут; у нас stages + `ask_user`, не нужен второй механизм |
| Shadow git + `git clean -fd` | Cline | Рискованно для рабочего дерева; наш snapshot/rewind безопаснее |
| XML-протокол «один tool за сообщение» | Cline legacy | У нас JSON-действие и батчинг чтений; XML-парсер — источник ошибок |
| `/undo` только своих коммитов | Aider | Не покрывает правки вне git; наш rewind покрывает все записи через инструмент |
| Телеметрия по умолчанию | Cline | Приватность; у нас её нет |
| Voice / watch AI-комментариев | Aider | Не наша поверхность; дублирует ОС/редактор |
| Fuzzy-применение патчей по edit distance | Aider (закомментировано) | Автор сам отключил; «примерно» опасно для кода |

---

## 7. Источники

| Файл в `shots/` | Источник | Лицензия |
|---|---|---|
| `aider-docs-repomap.md` | `aider/website/docs/repomap.md` @ `5dc9490`; https://aider.chat/docs/repomap.html | Apache-2.0 |
| `aider-docs-git.md` | `aider/website/docs/git.md` @ `5dc9490`; https://aider.chat/docs/git.html | Apache-2.0 |
| `aider-docs-benchmarks.md` | `aider/website/docs/benchmarks.md` @ `5dc9490` | Apache-2.0 |
| `aider-docs-unified-diffs.md` | `aider/website/docs/unified-diffs.md` @ `5dc9490` | Apache-2.0 |
| `aider-code-repomap-excerpt.txt` | `aider/repomap.py` строки 100–180, 360–520 | Apache-2.0 |
| `aider-code-autocommit-excerpt.txt` | `aider/coders/base_coder.py` строки 1590–1630, 2375–2420 | Apache-2.0 |
| `cline-docs-plan-and-act.mdx` | `docs/core-workflows/plan-and-act.mdx` @ `271201e`; https://docs.cline.bot/core-workflows/plan-and-act | Apache-2.0 |
| `cline-docs-checkpoints.mdx` | `docs/core-workflows/checkpoints.mdx` @ `271201e`; https://docs.cline.bot/core-workflows/checkpoints | Apache-2.0 |
| `cline-docs-cline-rules.mdx` | `docs/customization/cline-rules.mdx` @ `271201e`; https://docs.cline.bot/customization/cline-rules | Apache-2.0 |
| `cline-docs-auto-approve.mdx` | `docs/features/auto-approve.mdx` @ `271201e`; https://docs.cline.bot/features/auto-approve | Apache-2.0 |
| `cline-docs-tools.mdx` | `docs/tools-reference/all-cline-tools.mdx` @ `271201e` | Apache-2.0 |
| `cline-code-checkpoints-excerpt.txt` | `sdk/packages/core/src/hooks/checkpoint-hooks.ts` строки 330–440, 580–720 | Apache-2.0 |
| `cline-code-planmode-excerpt.txt` | `sdk/packages/shared/src/prompt/cline.ts` строки 1–60 | Apache-2.0 |
| `ours-*.txt` | машинный capture нашего CLI (рецепт в `shots/README.md`) | — |
