# Предложения 0.1.3.5 — Aider и Cline

**База разбора:** `2f3ccc2` (v0.1.3-work).
**Дата:** 2026-12-11.
**Правило серии:** здесь только предложения. `accepted`/`rejected` решает владелец; код продукта в этом слоте не менялся.
**A20:** ни одно предложение не вводит лимит по токенам, `max_output_tokens` или «влезь в N КБ» в промптах/проверках. Размер карты репозитория, компакции и бенчмарка регулируется временем, шагами и физическим окном контекста; большие выводы уходят в артефакты существующим механизмом.
**Лицензии:** оба источника — Apache-2.0. Код не копируется; берутся идеи и переписываются на stdlib в нашем стиле. Атрибуция — по образцу `docs/harness/ИСТОЧНИКИ-ИДЕЙ.md`.

## Таблица

| id | Область | Изменение | Риск | Лицензия | Источник | Рекомендация |
|---|---|---|---|---|---|---|
| S135-01 | repo-map | Добавить `code-map` — ранжированную карту репозитория (символы + граф ссылок + PageRank), по запросу, без token-budget | medium | Apache-2.0 | `aider@5dc9490: aider/repomap.py; docs/repomap.md` | взять |
| S135-02 | edit-protocol | Добавить действие `edit` с SEARCH/REPLACE-блоками: точное совпадение, допуск ведущих пробелов, «Did you mean», счётчик неудач, fallback на `write` после 3 | medium | Apache-2.0 | `aider@5dc9490: aider/coders/editblock_coder.py, search_replace.py, editblock_prompts.py` | взять |
| S135-03 | edit-protocol | Добавить unified-diff формат (`udiff`) с частичным применением хунков | high | Apache-2.0 | `aider@5dc9490: aider/coders/udiff_coder.py; docs/unified-diffs.md` | не брать (пока) |
| S135-04 | git | Опциональный auto-commit после успешного батча правок: детерминированное сообщение из действия/файлов, trailer `Co-authored-by: sqwidix (<model>)`, по умолчанию off, без push | low | Apache-2.0 | `aider@5dc9490: aider/repo.py, docs/git.md` | взять |
| S135-05 | git | Dirty-commit пользовательских изменений перед правкой агента | low | Apache-2.0 | `aider@5dc9490: aider/repo.py` | у нас лучше: pre-write snapshot/write journal вместо коммита в историю пользователя |
| S135-06 | modes | Жёсткая read-only Plan-фаза: `--mode plan`, набор действий только read/grep/search/web/ask/finish, `plan`-артефакт, явный переход в act | medium | Apache-2.0 | `cline@271201e: docs/core-workflows/plan-and-act.mdx; sdk/packages/shared/src/prompt/cline.ts; extensions/tools/command-guard.ts` | взять |
| S135-07 | modes | Раздельные маршруты `[model.architect]` и `[model.editor]`: план — архитектор, применение — редактор; fallback на основную модель | low | Apache-2.0 | `aider@5dc9490: aider/coders/architect_coder.py; aider/args.py` | взять |
| S135-08 | checkpoints | Чекпоинт на каждую мутирующую запись + CLI `sessions rewind --list/--to <seq>` поверх существующего `rewind.py` | medium | Apache-2.0 | `cline@271201e: sdk/packages/core/src/hooks/checkpoint-hooks.ts; docs/core-workflows/checkpoints.mdx` | взять |
| S135-09 | checkpoints | Три режима восстановления: files / task-only / both | medium | Apache-2.0 | `cline@271201e: docs/core-workflows/checkpoints.mdx; sdk/packages/core/src/session/checkpoint-restore.ts` | взять |
| S135-10 | rules | Условные правила по glob-путям (`paths:` frontmatter) для AGENTS.md/skills; невалидный frontmatter — fail-closed | low | Apache-2.0 | `cline@271201e: docs/customization/cline-rules.mdx` | взять |
| S135-11 | rules | Тумблеры включения/выключения каждого правила | low | Apache-2.0 | `cline@271201e: docs/customization/cline-rules.mdx` | не брать: у skills уже есть `disabled`, для AGENTS.md UI не нужен |
| S135-12 | approvals | Политика auto-approve по классам действий (read project/all, write project/all, browser, MCP) при сохранении JEV для опасного | medium | Apache-2.0 | `cline@271201e: docs/features/auto-approve.mdx; apps/vscode/src/shared/AutoApprovalSettings.ts` | взять |
| S135-13 | approvals | Модель сама помечает команду `requires_approval` | low | Apache-2.0 | `cline@271201e: docs/features/auto-approve.mdx` | у нас лучше: JEV fail-closed; shell у нас нет (T-32) |
| S135-14 | context | `@path` и `@dir/` в задаче/чате: файл как `<untrusted_content>`, папка — список + содержимое через artifact offload | low | Apache-2.0 | `cline@271201e: docs/core-workflows/working-with-files.mdx` | взять |
| S135-15 | context | Модельная компакция с цепочкой предыдущих summary, извлечением file-ops и сохранением стабильного префикса; механическая — fallback | medium | Apache-2.0 | `cline@271201e: sdk/packages/core/src/extensions/context/agentic-compaction.ts; docs/features/auto-compact.mdx` | взять |
| S135-16 | errors | Один retry на пустой ответ до первого контента, с агрегацией usage и запретом retry после первого part | low | Apache-2.0 | `cline@271201e: sdk/packages/llms/src/providers/middleware/retry-empty-response.ts` | взять |
| S135-17 | errors | Детект одинаковых действий подряд: после N идентичных `action.key()` — наблюдение и счётчик ошибок протокола | low | Apache-2.0 | `cline@271201e: apps/vscode/src/core/prompts/responses.ts (repeatedToolCall)` | взять |
| S135-18 | benchmark | Сценарий «правка существующего кода»: стаб + тесты + второй шанс по выводу тестов, в Docker/netns, со своим фикстурным набором | medium | Apache-2.0 (код), упражнения не копируем | `aider@5dc9490: benchmark/README.md; docs/benchmarks.md` | взять |
| S135-19 | checkpoints | Shadow-git со stash-коммитами и `git clean -fd` при restore | medium | Apache-2.0 | `cline@271201e: checkpoint-hooks.ts, checkpoint-restore.ts` | у нас лучше: snapshot + write journal + hmac rewind, без git-истории |
| S135-20 | rules | `.clinerules` + `.cursorrules` + `.windsurfrules` + AGENTS.md как единая иерархия | low | Apache-2.0 | `cline@271201e: docs/customization/cline-rules.mdx` | у нас лучше: AGENTS.md уже стандарт, проектные команды с sha256 |
| S135-21 | mcp | Per-tool `autoApprove` для MCP | low | Apache-2.0 | `cline@271201e: docs/mcp/mcp-overview.mdx; docs/features/auto-approve.mdx` | у нас лучше: `allowed_tools` allowlist + 16 KB output + stdio-only |
| S135-22 | telemetry | Opt-out телеметрии (`DO_NOT_TRACK`, файл настроек) | low | Apache-2.0 | `aider@5dc9490: aider/analytics.py; cline@271201e: docs/enterprise-solutions/monitoring/telemetry.mdx` | у нас лучше: телеметрии нет вообще |
| S135-23 | watch | `--watch-files` с AI-комментариями `AI!`/`AI?` | low | Apache-2.0 | `aider@5dc9490: aider/watch.py, watch_prompts.py` | не брать: не наша поверхность, дублирует редактор |
| S135-24 | voice | Запись и транскрипция голоса | low | Apache-2.0 | `aider@5dc9490: aider/voice.py` | не брать: вне CLI-ядра, лишние зависимости |
| S135-25 | rules | `.aiderignore` / `.clineignore` как фильтр доступа | low | Apache-2.0 | `aider@5dc9490: aider/repo.py; cline@271201e: docs/resources/deprecations.mdx` | не брать: Cline сам признал ложной безопасностью; у нас `secret_paths` fail-closed |
| S135-26 | history | Полнотекстовый поиск по истории задач с сортировкой по цене/токенам | medium | Apache-2.0 | `cline@271201e: docs/core-workflows/task-management.mdx` | не брать в 0.1.4.0: пересекается с H-SCAN #13 (owner-gate) |
| S135-27 | context | Focus Chain / todo-лист как отдельный слой | low | Apache-2.0 | `cline@271201e: docs/resources/deprecations.mdx; docs/H-SCAN-HARNESSES-ВНЕДРЕНИЕ.md #9` | не брать: Cline депрекейтнул; у нас stages + `ask_user` |

**Итого:** 27 предложений — взять 14, не брать 7, у нас лучше 6.

## Детали по приоритетным

### S135-01. `code-map`: карта репозитория без token-budget

**Что.** Новый read-only инструмент `code-map` (или действие `map`), который по запросу возвращает:
- список файлов с ключевыми символами (класс/функция/метод, строки);
- граф «файл → файл» по ссылкам на символы;
- ранжирование PageRank с персонализацией на текущую задачу/открытые файлы;
- для топ-N — сигнатуры, а не тела.

**Почему.** Наш `code_search.py` ищет по запросу, но не отвечает на вопрос «что вообще есть в проекте». Из-за этого модель тратит шаги на `grep`/`read` вслепую. Aider доказывает, что структурная карта снижает число итераций; Cline обходится `search_codebase` + `@mentions`, но у него есть UI-обзор файлов.

**Как.** Без новых зависимостей: `extract_code_symbols()` уже даёт Python AST и regex-символы для TS/JS/Rust/Go; токенизация и `split_identifier()` уже есть. Граф строить по вхождениям идентификаторов в файлах (окно/файл), PageRank — 30–40 строк на stdlib. Выдавать карту как обычный результат инструмента; если она большая — существующий `_budget()` вынесет в артефакт, в контекст пойдёт хвост и ссылка. **Никакого `map_tokens`**: число файлов/символов ограничивается шагами и временем, а не токенами.

**Риск medium.** Ложные рёбра графа на динамических языках; карта может «зашуметь». Смягчение: top-N по рангу, явная пометка «карта неполная», тест на нашем же репозитории (сравнить с `ls`/`grep`).

**Источник.** Aider `repomap.py` (tree-sitter tags + PageRank + бинарный поиск под бюджет). Берём граф/ранжирование, **не** берём бюджет и tree-sitter-зависимость.

### S135-02. Действие `edit` с SEARCH/REPLACE

**Что.** Новое действие `edit` с параметрами `path`, `search`, `replace` (или списком блоков), которое:
1. ищет точное совпадение;
2. допускает отсутствие ведущих пробелов;
3. срезает лишнюю пустую первую строку;
4. при неудаче возвращает `SearchReplaceNoExactMatch` с «Did you mean» (похожие строки) и списком уже применённых блоков;
5. после 3 неудач подряд разрешает fallback на `write`.

**Почему.** Сейчас `write` требует полного содержимого файла: для большой правки это дорого и рискованно (модель может потерять неизменённые куски). SEARCH/REPLACE — проверенный формат Aider, который к тому же даёт точную диагностику. Наш `write_checked(expected_digest)` уже защищает от гонок; `edit` должен использовать тот же `atomic_write_bytes` + `write_journal` + `ReadTracker.invalidate`.

**Риск medium.** Новый парсер и класс ошибок; нужно не сломать parity-тест порта и JEV-опасность (запись — опасное действие вне workspace). Смягчение: `edit` — тот же handler `write` по правам, отдельный парсер, тесты на фикстурах Aider-стиля (свои, не копия).

**Источник.** Aider `editblock_coder.py`, `search_replace.py`, `editblock_prompts.py`.

### S135-04. Опциональный auto-commit

**Что.** Секция `[git]`:
```toml
[git]
auto_commit = "off"      # off | per_step | per_task
message = "auto"         # auto | template
trailer = true           # Co-authored-by: sqwidix (<model>)
```
- `off` по умолчанию;
- `per_step` — коммит после успешного батча записей (одно действие `write`/`edit` или несколько подряд);
- сообщение детерминированное: `sqwidix: <action> <paths>` + trailer; без вызова модели (в отличие от Aider weak-model);
- только `git add` конкретных файлов + `git commit -- <paths>`; никогда `push`, никогда `--no-verify` по умолчанию;
- если репо грязное — не коммитить чужие изменения, только файлы агента; если файл был грязным до записи — предупредить и не коммитить (наш write journal знает before-sha).

**Почему.** Это удобно для пользователей, которые хотят видеть историю правок агента, но не хотят отдавать git-историю инструменту по умолчанию. Aider делает это всегда; Cline не делает вообще. Наш вариант — посередине.

**Риск low.** Ошибка git не должна ломать run: ловить, писать наблюдение, продолжать. Секреты в сообщение не попадают (redact).

### S135-06. Жёсткая Plan-фаза

**Что.** `sqwidix run --mode plan` (и `chat`):
- доступны только `read`, `grep`, `search_text`, `search_files`, `code-map`, `web_search`, `web_fetch`, `ask_user`, `finish`;
- `write`/`edit`/`browser_click`/`browser_type`/`spawn` запрещены на уровне `ACTIONS`/execution profile, а не только промпта;
- финал — `finish` с `report`-планом; план сохраняется артефактом сессии;
- переход в act — только новой командой/подтверждением владельца (в CLI — `--resume <session> --mode act` после `ask_user`), не тем же ходом.

**Почему.** Наш `careful` — это подтверждения на каждое действие, а не read-only фаза. Cline доказывает, что жёсткий запрет (command-guard) работает лучше уговора в промпте. Нам это даст дешёвый «подумать» без риска записи и без отдельного UI.

**Риск medium.** Две модели поведения в одном CLI; нужно не сломать resume/checkpoint. Смягчение: mode — поле в checkpoint, `--resume` без mode наследует; тесты на попытку `write` в plan → отказ, шаг засчитан, JEV не тратится.

**Источник.** Cline `PLAN_MODE_INSTRUCTIONS`, `command-guard.ts`.

### S135-07. Architect/editor

**Что.** `[model.architect]` и `[model.editor]` — отдельные маршруты (как `fallback`/`mini`). `--mode architect`: архитектор получает задачу+карту, отвечает планом; после подтверждения редактор получает план и применяет правки. Оба расхода — в общий бюджет сессии, теги модели в отчёте.

**Почему.** Дешёвая/сильная модель для плана и быстрая для правок — практичный способ повысить качество без роста стоимости. Aider делает это через `editor_model`/`editor_edit_format`; у нас уже есть `model.mini` и `model.fallback`, добавление третьего маршрута — малая правка конфига.

**Риск low.** Конфиг и промпт; нет новых действий.

### S135-08. Чекпоинт на мутацию + `sessions rewind`

**Что.** Сейчас `checkpoint_every = 10` шагов. Предложение:
- писать checkpoint перед каждой мутирующей записью (в дополнение к каждым 10 шагам);
- `sessions rewind --list` — список точек (seq, файлы, время);
- `sessions rewind --to <seq> [--dry-run]` — откат файлов к точке через `rewind.py`;
- `rewind` уже проверяет hmac и отказывается при внешней правке — это сохраняется.

**Почему.** Cline делает снимок на пользовательский ход (в коде) и обещает на каждый tool use (в доках); нам нужен честный per-mutation чекпоинт, потому что у нас нет git-страховки. Наш `write_journal` уже пишет before/after sha и версии блобов, так что это в основном CLI-обвязка.

**Риск medium.** Откат может затереть работу пользователя после чекпоинта; нужен `--dry-run`, список затронутых файлов и подтверждение. Не откатывать, если после точки были внешние правки (уже есть).

### S135-09. Три режима restore

**Что.** `sessions restore --to <seq> --files|--task|--both`:
- `--files` — откат файлов, история сообщений остаётся;
- `--task` — обрезать `session.jsonl`/историю до seq, файлы не трогать;
- `--both` — и то, и другое.
Перед `--task` — сохранить копию журнала (append-only не переписываем: пишем `restore`-запись и новую «ветку»/fork, а не удаляем).

**Почему.** Cline даёт пользователю выбор «что именно откатить»; это снижает страх экспериментов. У нас `sessions fork` уже есть, но нет «откатить сообщения, оставить файлы».

**Риск medium.** Потеря истории; смягчение — append-only `restore`-событие + `fork` вместо удаления, явное подтверждение.

### S135-10. Условные правила по путям

**Что.** В AGENTS.md/skills поддержать YAML frontmatter:
```yaml
---
paths:
  - "harness/src/**"
  - "docs/**"
---
```
Правило активно, только если в контексте есть файл, подходящий под glob (упоминание, открытый файл, цель действия). Без frontmatter — всегда. Невалидный frontmatter — **ошибка загрузки правила** (fail-closed), а не «грузим сырым».

**Почему.** У нас AGENTS.md и skills грузятся всегда; на большом проекте это шум. Cline делает ровно это, но fail-open; мы возьмём идею с нашим trust-подходом.

**Риск low.** Glob-матчер на stdlib (`fnmatch`/`pathlib.match`), тесты на ложные срабатывания.

## Детали по «у нас лучше»

- **S135-05 (dirty-commit).** Aider коммитит грязные файлы перед правкой, чтобы `/undo` работал. Это меняет историю пользователя без спроса. У нас `snapshot.py` + `write_journal.py` дают pre-image и версии блобов, а `rewind.py` откатывает только записи агента, не трогая коммиты. Оставляем как есть; auto-commit (S135-04) — только opt-in.
- **S135-13 (model-declared approval).** Cline доверяет модели флаг `requires_approval`. У нас JEV — отдельный дешёвый классификатор, пороги зашиты, при сбое моста опасное блокируется (`КОНТРАКТ §4`). Это сильнее; не меняем.
- **S135-19 (shadow-git).** Cline восстановление делает `git reset --hard` + `git clean -fd`, спасая untracked в приватный ref. Наш `rewind` не запускает git и отказывается при разрыве истории; `snapshot` исключает секреты/VCS/симлинки. Оставляем.
- **S135-20 (.clinerules).** Мы уже поддерживаем AGENTS.md как стандарт; проектные команды `.harness/commands/*.md` проверяются по sha256 и сужают `max_permission` (`commands.py`). Cline правила не хеширует и fail-open. Оставляем.
- **S135-21 (MCP autoApprove).** У нас `McpGate` с `allowed_tools`, 16 KB output, только stdio; HTTP — probe-only (`mcp.py`). Cline `autoApprove` — список инструментов без allowlist по умолчанию. Оставляем.
- **S135-22 (telemetry).** У нас нет телеметрии; Aider opt-in 10 %, Cline on by default. Оставляем.

## Что это даст в 0.1.4.0

Приоритет 1 (дешёво, высокая отдача): S135-01, S135-02, S135-06, S135-08, S135-10, S135-14, S135-17.
Приоритет 2 (средняя сложность): S135-04, S135-07, S135-09, S135-12, S135-15, S135-16, S135-18.
Не трогать в 0.1.4.0: S135-03, S135-11, S135-23–S135-27.
