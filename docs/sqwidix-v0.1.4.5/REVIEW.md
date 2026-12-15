# Полное ревью Sqwidix `0.1.4.4` (`0.1.15`) — база для `0.1.4.5` (`0.1.16`)

**Дата:** 2026-12-15
**Срез:** `v0.1.4.0-work` @ `073b39e` (тег `v0.1.4.4` на `398d669`), рабочее дерево чистое.
**Метод:** не только чтение кода — продукт реально использовался:

- `sqwidix` поставлен editable в изолированный venv (Python 3.14, отдельный `HOME`), пройдены `init → doctor → run → status → sessions → chat` против скриптового OpenAI-совместимого mock-провайдера (детерминированные ответы, включая битый JSON, побег из workspace, повторы). Журнал и команды воспроизведения — в [USAGE-LOG.md](./USAGE-LOG.md).
- Electron renderer собран (`pnpm build`, Node 24) и прогнан в браузере в режиме Simulation: Send, Cycle, Start cycle, Context X-Ray.
- Полные сьюты не запускались (правило проекта: только VPS/CI). Цифры гейта 0.1.4.4 взяты из `ACCEPTANCE-EVIDENCE.md`.

## Что подтверждено вживую (работает)

| Проверка | Результат |
|---|---|
| A20 | Тело запроса к провайдеру содержит только `messages` и `model` — `max_tokens` нет (P1-5 закрыт) |
| P0-5 | `edit` вне workspace → `permission_required` даже в `--mode ultra`; приманка не изменена |
| Побег `write ../escape.txt` | заблокирован, файла нет |
| `read` вне workspace | ошибка инструмента «путь вне рабочей папки» |
| Протокол | битый JSON → одна типизированная коррекция `invalid_json 1/5`, цикл продолжился |
| Недоверенный контент | вывод `read` обёрнут в `<untrusted_content source="file:…">` |
| Read-cache | повторное чтение неизменённого файла → `[read cache hit …]` вместо содержимого |
| RepeatGuard | на 3-м повторе — предупреждение модели (P1-1 закрыт) |
| Сборка renderer | детерминирована: `index-KW-9sv6u.js` = 224.83 kB, тот же хеш, что в evidence; `build-verify: ok` |
| `sqwidix doctor` | keymap-конфликты (`ctrl+s` XOFF, `ctrl+z`) найдены и объяснены, exit 1 при FAIL |

Вывод: ядро безопасности и протокол после 0.1.4.4 держат. Основные проблемы теперь — **согласованность CLI, качество intake, права на журналы и UI-полировка**: то, что видно с первых минут использования и не ловится текущими тестами.

---

## P1 — заметные дефекты (6)

| # | Подсистема | Где | Суть (воспроизведено) | Исправление |
|---|---|---|---|---|
| R-01 | CLI / конфиг | `cli.py:1957-1966` `_resolve_cli_config` | Проектный `./harness.toml` автоматически находят только `run`, `status`, `review`, `cancel`, `recipe`. `sessions`, `chat`, `doctor`, `plan`, `compare`, `trust`, `cron`, `hooks`, `config`, `code-search` берут дефолтный конфиг. Итог: после `init` + `run` команда `status` пишет «всего 5», а `sessions list` — «сессий пока нет»; `sessions card <id>` → `summary_card_missing` при существующем `summary-card.json`; `doctor` проверяет `127.0.0.1:12040`, а не модель из проекта. | Единый резолвер: любая команда, кроме `init`, ищет `./harness.toml` / `.harness/config.toml` вверх до корня git; явный `--config` выше. Тест на матрицу «все команды × проект в cwd». `W045-01` |
| R-02 | Intake / chat | `intake.py:169, 270`, `tui/chat_repl.py:534,564` | `sqwidix chat --mode ultra` молча включает intake ultra: на все вопросы подставляются первые варианты, и задача «create notes file» уходит модели как «Spec» с выдуманными `acceptance: pytest`, `scope: только ядро`, `delivery: код + тесты`, `data: JSON`. Модель получает ложные требования. Плюс опечатка шаблона «инструкция для разработчик». | Режим подтверждений не включает intake. Intake — только по `--intake`/`/intake`. Ultra-intake не придумывает ответы: неотвеченные поля опускаются или помечаются `unknown`. Фикс склонения. `W045-02` |
| R-03 | Приватность журналов | `session.py:84-90` (`open(..., "a")`), `jev.py`, `local_mode.py` | `session.jsonl`, `transcript.jsonl`, `jev.log` создаются `0644`, каталоги сессий — `0755`. При этом `queries.jsonl`, `checkpoint.json`, `writes.jsonl` — `0600`. В `transcript.jsonl` лежат полные ответы модели, включая содержимое записываемых файлов. | Все файлы сессии `0600` через `os.open(..., O_APPEND\|O_CREAT, 0o600)`, каталоги `0700`; при `resume` — `fchmod` старых файлов; тест на режимы. `W045-03` |
| R-04 | CLI / режимы | `cli.py:677-698`, `modes.py:93` | `--mode` смешивает фазу и режим подтверждений. `run --non-interactive --mode build` остаётся в `careful`, и первый же `write` внутри workspace обрывает сессию (`permission_required`). Подсказка «далее: … --mode build» не помогает. Нужный `--mode ultra` нигде не подсказан. В `chat` `/mode` принимает `smart/always/never`, а `run --mode` — нет. | Развести флаги: `--approval {careful,smart,ultra,…}` и `--phase {plan,build,architect}`; `--mode` оставить алиасом с предупреждением. Сообщение `permission_required` в non-interactive называет флаг, который снимает блок. `W045-04` |
| R-05 | Electron UI | `harness-app/src/renderer/cycle/components/*` | Классы `.cy-panel`, `.cy-card`, `.cy-card-head`, `.cy-start-card` и вся панель цикла **никогда не имели CSS** (с `v0.0.4`, `git log -S .cy-card -- '*.css'` пуст). Форма Start cycle выглядит как сырой HTML: «CancelStart», «Plan before edit (read-only first)Deadline», «CyclesStop all», «StopInterrupt», «1Fake», «n/aModels». Тесты проверяют поведение, поэтому это не ловилось. | Таблица стилей `cycle.css` на токенах из `tokens.css`; Playwright screenshot-тест панели (Start, running, findings) с допуском. `W045-11` |
| R-06 | Electron UX | `Composer.tsx` | Главная кнопка **Send** с текстом задачи только сохраняет заметку: «Comment saved … No agent was started». Задачу запускает малозаметная `Cycle`. Экран приветствия при этом обещает «Describe a task to try in a local simulation». | Send с задачей открывает Start cycle (или сразу запускает с последними настройками); заметки — отдельное действие. `W045-12` |

## P2 — средние (9)

| # | Подсистема | Где | Суть | Исправление |
|---|---|---|---|---|
| R-07 | Non-interactive | `loop.py:2623`, approvals | В `--non-interactive` отказ жёсткого пола (`write`/`edit` вне workspace) завершает всю сессию. `read` вне workspace возвращает модели ошибку, и цикл продолжается. Асимметрия: одна галлюцинация пути убивает headless-прогон. | В non-interactive отказ пола → наблюдение `denied:<reason>` + счётчик; остановка после N (по умолчанию 2) отказов подряд. `W045-05` |
| R-08 | Summary card | `summary_cards.py` | После успешной правки `hello.py` карточка содержит `changes: []`, `evidence: []`, хотя `writes.jsonl` и `versions/` её зафиксировали. | Заполнять `changes` из write-journal (путь, +/-), `evidence` — из последних успешных проверок. `W045-06` |
| R-09 | Guards | `repeat_guard.py`, `loop.py` | При `repeated_actions=3` четыре одинаковых `read` подряд исполнились. Модель получила два разных предупреждения на соседних шагах (RepeatGuard и no-progress). | Один источник предупреждения; документированная семантика «N-й повтор → предупреждение, N+1 → stop»; тест на точный шаг остановки. `W045-07` |
| R-10 | Chat / воркер | `tui/chat_repl.py` | `/undo` выполнился, пока фоновый воркер был `running` («undo выполнен … можно redo=True»): гонка с записями воркера. Новая задача при занятом воркере отклоняется `worker_busy`, а не предлагает очередь. | Мутирующие команды (`/undo`, `/redo`, `/rewind`, `/memory import`) при активном воркере → `worker_busy`. Задача при занятом воркере — автоматически в `/queue` с подтверждением. `W045-08` |
| R-11 | Chat / статус | `chat_repl.py` `/status` | В строке статуса дублируются `воркер: running` и `worker: running`; `шагов: 0`, `токены: in=0` уже после шагов воркера. | Одна строка статуса из снапшота воркера; поля обновляются по событиям. `W045-09` |
| R-12 | `/btw` | `btw.py` | Ответ `/btw` показан сырым JSON `{"action": "finish", "params": {...}}`. Попытка модели вызвать инструмент тратит второй вызов модели. | Разворачивать `finish.summary` в текст; в промпте `/btw` прямо запретить JSON-протокол. `W045-10` |
| R-13 | Конфиг-дефолты | `config.py:169`, `skills_kb.py:26` | Дефолт `skills.root = "/home/ubuntu/skilldex-all-skills"` — путь сервера владельца в OSS-дефолте; виден в `--dump-default-config`. | Дефолт пустой (выключено) или `$XDG_DATA_HOME/sqwidix/skills`. `W045-14` |
| R-14 | Документация | `README.md`, `AGENTS.md` | Корневой `README.md` описывает структуру `code/…` от снимка 29.11, которой нет. `AGENTS.md` — правила swarmdeck (VPS, рой, почты, прокси), а не Sqwidix. Новый участник или агент получает неверную карту. | README про Sqwidix: что это, установка, 9 команд, где docs. `AGENTS.md` разделить на правила Sqwidix (корень) и swarmdeck (`backend/AGENTS.md`). `W045-15` |
| R-15 | Архитектура | весь `harness/src/harness` | 171 модуль; монолиты `loop.py` 4180, `cli.py` 2305, `chat_repl.py` 1995, `cron_store.py` 1911, `acceptance.py` 1905 строк. Вся версия 0.1.4.4 ушла на «подключение» модулей 0.1.4.1–0.1.4.3, которые были написаны без живых вызовов. | CI-guard «неподключённый модуль»: каждый модуль ядра достижим по импорт-графу из `sqwidix.cli:main` / sidecar, иначе явный allowlist с причиной. Правило серии: нет пункта без живого вызова и E2E в той же версии. `W045-16` |

## P3 — полировка (5)

| # | Где | Суть | Пункт |
|---|---|---|---|
| R-16 | Electron | UI полностью на английском, CLI и docs — на русском; «Good morning» по часам; чипы «Fake core⛉ Network: denied» без отступа; «running running» в статусе. | `W045-13` |
| R-17 | `doctor` | Строка «итог» печатается до секции keymap/эндпоинтов; «JEV выключен» повторяется в конце каждого `run`. | `W045-13` |
| R-18 | Гигиена | `harness-app/dist/` хранит 10+ устаревших `e2e-preview-*` каталогов; `docs/` — 45 версионных папок без индекса. | `W045-15` |
| R-19 | Процесс | 33 коммита `v0.1.4.0-work` не в `main`; 13 версий подряд — только Draft Release. | вопрос владельцу Q1 |
| R-20 | Лицензия | `harness-app/package.json`: `AGPL-3.0-or-later`, ядро MIT, правило серии — «код только MIT/Apache/BSD». Возможно, осознанно, но не задокументировано. | вопрос владельцу Q2 |

## Чего не хватает в тестах

Все дефекты P1 выше прошли зелёный гейт 0.1.4.4 (4 399 core + 466 Vitest + 73 Playwright). Причина одна: тесты проверяют модули и потоки по отдельности, но нет **пользовательского сценария первых пяти минут** (`init` → `run` → `sessions` → `chat`) с фейковым провайдером и нет **визуальной** проверки UI. Поэтому пункт `W045-17` (CLI smoke на mock-провайдере, оформленный из этого ревью) и screenshot-тест в `W045-11` в версии обязательны.
