# Sqwidix v0.1.2 — корпус бенчмарков

## Как запускать

1. Зафиксировать SHA, исходные тексты, CLI-флаги и два профиля: только `[model]` и `[model] + [model.mini]`. Использовать согласованный ZakAPI `opencode/deepseek-v4.1-flash-1017`. Ключ брать из настроенного файла на стенде.
2. Запускать `sqwidix run --non-interactive` с JSON-отчётом, в отдельном рабочем каталоге для каждой попытки. Сохранить исходный текст из [канонического корпуса](../sqwidix-v0.1.0/BENCHMARK-CORPUS.md). Начальные лимиты сравнения — 240 с и 8 шагов, как у исходных вариантов v0.1.1. Зафиксировать фактические параметры команды перед запуском. Для длинных генераций в профиле задаётся `[model] timeout = 230`; потолок вывода по умолчанию — `max_output_tokens = 16384` и может быть переопределён в `[model]`.
3. Сначала один явный запрос диагностики, затем live-job, затем последовательные стендовые прогоны. Использовать два профиля для каждой CAN-задачи. В первой попытке передавать канонический текст дословно.
4. Если внешняя причина подтверждена и согласованный бюджет позволяет, повторить исходный вариант один раз после восстановления провайдера. Если найден дефект Sqwidix, исправить и перезапустить затронутый сценарий на новом SHA. Каждый диагностический вариант и каждый повтор получают отдельную запись. Для релизного зачёта нужны успешные исходные варианты на финальном коде.
5. Исторические результаты Hermes использовать с их фактическим маршрутом и причиной остановки. Отразить статус Gemini по решению о сравнительном охвате. [Условия v0.1.1](../sqwidix-v0.1.1/BENCHMARK-RESULTS.md)

## Проверка артефакта и отчёт

Канонические тексты, маршрут, профили и лимиты закреплены в [`checks/corpus/can-corpus.json`](../../checks/corpus/can-corpus.json). Проверка одного файла:

```bash
python3 -I -B checks/corpus.py artifact --scenario CAN-01 --path CASE/work/pelican.svg --json
python3 -I -B checks/corpus.py artifact --scenario CAN-02 --path CASE/work/ogre.html --json
python3 -I -B checks/corpus.py artifact --scenario CAN-03 --path CASE/work/analog_clock.html --json
```

Сборка записи из каталога прогона (CLI, stop reason, проверка файла и расход — отдельными полями):

```bash
python3 -I -B checks/corpus.py report --case CASE --scenario CAN-01 --json [--shot-dir CASE/shots]
```

Рядом с `events.jsonl` кладётся `run.json` с SHA, версией, сценарием, профилем, вариантом, флагами, лимитами и `prompt_sha256`. Ключи и токены в отчёт не попадают. Положительные и дефектные фикстуры прогоняются командой `python3 -I -B checks/corpus.py selftest --browser`; браузерная часть требует optional extra `playwright`.

Полный прогон одного сценария корпуса на стенде собирает профиль, запускает CLI, кладёт рядом `run.json` и `result.json` и печатает однострочную сводку:

```bash
checks/run_can.sh SOURCE_DIR KEY_PROFILE OUT_ROOT PROFILE SCENARIO [PYTHON]
```

Окружение: `SQWIDIX_CAN_SHA` — штамп SHA; `BROWSER_PYTHON` — интерпретатор с Playwright для проверки артефакта (без него проверка вернёт `browser_unavailable`, исход CLI сохранится); `SQWIDIX_CAN_SECONDS` / `SQWIDIX_CAN_STEPS` / `SQWIDIX_CAN_MODEL_TIMEOUT` — лимиты и таймаут модели. Живой smoke делегирования `[model] + [model.mini]`:

```bash
checks/run_smoke.sh SOURCE_DIR KEY_PROFILE OUT_DIR [PYTHON]
```

## CAN

Все сценарии требуют CLI-код 0 и штатный `finish`. Проверка артефакта выполняется независимо от исхода CLI.

| ID | Файл | Проверка артефакта и протокола |
|---|---|---|
| `CAN-01` | `pelican.svg` | SVG разбирается как XML, `rsvg-convert` рендерит PNG, поиск и чтение файла подтверждены, ошибок протокола 0. |
| `CAN-02` | `ogre.html`, снимок PNG | Автономный HTML в Chromium, ошибок JS и внешних запросов 0. Патруль проверяется при переключении в обе стороны, факел меняется со временем. Критерий проверяет видимое поведение, артефакт может использовать SVG или Canvas. |
| `CAN-03` | `analog_clock.html` | Chromium проверяет числа 1–12, изменение Canvas менее чем за секунду и смену темы. Ошибок JS и внешних запросов 0. |

## REPO и делегирование

| ID | Проверка |
|---|---|
| `REPO-02` | Реальный патч, 8/8. [Точка входа](../../checks/real_scenario_patch.py) |
| `REPO-03` | Self-dev, 12/12. [Точка входа](../../checks/self_dev_scenario.py) |
| `REPO-04` | Code action, 7/7, патч на диске и наблюдаемый scope сетевой изоляции. [Точка входа](../../backend/scripts/code_action_scenario.py) |
| `REPO-05` | Живой Promptfoo, backlog v2 проходит JSON Schema. Фиксировать версии Node и Promptfoo, модель и лимит вывода. [Сценарий](../../deploy/promptfoo/backlog-is-json.yaml) |
| `REPO-06` | Живой role eval с рабочим и ошибочным репозиториями. [Команда](../../scripts/run-live-acceptance.sh) |
| `SMOKE-MINI` | `spawn → read → finish → wait_children`, отчёты обоих агентов и единственное чтение ожидаемого файла дочерним агентом. Зафиксировать протокол, дочерние события, учёт бюджета и проверку потолка конкурентности. |

Результат каждого запуска записывается с кодом выхода, stop reason, проверкой файла, расходом или статусом неизвестного расхода. [Журнал](BENCHMARK-RESULTS.md)
