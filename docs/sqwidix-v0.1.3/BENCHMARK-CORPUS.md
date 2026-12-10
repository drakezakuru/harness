# Sqwidix v0.1.3 — корпус бенчмарков

## Как запускать

1. Зафиксировать SHA, исходные тексты, CLI-флаги и два профиля: только `[model]` и `[model] + [model.mini]`. Использовать согласованный ZakAPI `opencode/deepseek-v4.1-flash-1017`. Ключ — из настроенного файла на стенде (вне git, `0600`).
2. Перед живыми прогонами — один явный запрос проверки генерации: `harness doctor --offline --test-generation --json` (маршрут, Model ID, финальный текст). Затем корпус одной командой:

```bash
checks/run_corpus.sh SOURCE_DIR KEY_PROFILE OUT_ROOT [--profile model|model+mini] [--scenario CAN-01..CAN-03] [--retry-failed] [--dry-run]
```

Она выполняет health gate провайдера перед каждым кейсом, создаёт каталог кейса с `run.json`/`result.json`, в конце печатает сводку `corpus.py summary`. Одиночный сценарий — `checks/run_can.sh`, smoke — `checks/run_smoke.sh`.
3. Лимиты сравнения — `seconds = 240`, `steps = 8`, как у исходных вариантов v0.1.1; `[model] timeout = 230`, `max_output_tokens = 16384` по умолчанию. Лимиты в v0.1.3 не меняются.
4. Если внешняя причина подтверждена и согласованный бюджет позволяет, повторить исходный вариант один раз после восстановления провайдера. Диагностический повтор не заменяет исходную запись. Для релизного зачёта нужны успешные исходные варианты на финальном коде.
5. Исторические результаты Hermes — с фактическим маршрутом и причиной остановки; живой Gemini — только по отдельному решению владельца. [Условия v0.1.2](../sqwidix-v0.1.2/BENCHMARK-RESULTS.md)

## Целевые показатели

| KPI | Цель | Как считается |
|---|---|---|
| `K1` | 6/6 финишей | канонические прогоны в двух профилях, `stop_reason=finish`, exit 0 |
| `K2` | ≤ 2 ошибки протокола на прогон | поле `protocol_errors` в `result.json` |
| `K3` | ≤ 8 шагов на сценарий | поле `spend.steps` |
| `K4` | `summary` = ручной журнал v0.1.2 (13 строк) | `checks/corpus.py summary` на сохранённых кейсах |

<a id="contract-corpus"></a>
## Контракт `checks/run_corpus.sh`

```
run_corpus.sh SOURCE_DIR KEY_PROFILE OUT_ROOT
  [--profile model|model+mini] [--scenario CAN-01|CAN-02|CAN-03]
  [--retry-failed] [--dry-run] [--python PY] [--browser-python BP]
```

- Env: `SQWIDIX_CAN_SHA`, `SQWIDIX_CAN_SECONDS`, `SQWIDIX_CAN_STEPS`, `SQWIDIX_CAN_MODEL_TIMEOUT`, `SQWIDIX_LLM_HEALTH=0|1` (default 1), `BROWSER_PYTHON`.
- Health gate: `corpus.py health --config PROFILE`; при недоступном провайдере кейс не стартует и не тратит токены; причина `provider_unavailable` пишется в лог оркестратора, но не в кейс.
- `--dry-run` — печатает план (профили × сценарии, лимиты, путь вывода) и выходит 0.
- `--retry-failed` — после прохода повторяет только кейсы с `model_error` и подтверждённой внешней классификацией (одна повторная попытка на кейс, каталог `retry-*`).
- Exit: 0 — все кейсы `finish`; 1 — есть незавершённые; 2 — ошибка аргументов/конфигурации/манифеста.
- Сводка в конце — `corpus.py summary` по `OUT_ROOT` (markdown + JSON-путь в лог).

<a id="contract-summary"></a>
## Контракт `checks/corpus.py summary`

```
python3 -I -B checks/corpus.py summary --root OUT_ROOT [--json]
```

- Вход: `OUT_ROOT/*/result.json` (допустимо без `run.json` — поля SHA/варианта пустые).
- Строка: `case, sha, scenario, profile, variant, captured_at, cli_exit, stop_reason, protocol_errors, artifact_passed, artifact_reason, steps, input_tokens, output_tokens, unknown_usage_calls`.
- Порядок: `captured_at`, затем `case` — детерминирован.
- `missing_result` — строка с пометкой; нечитаемый `result.json` — в `errors`, exit 2; иначе exit 0.
- Ручная правка цифр в журнале запрещена: отчёт и журнал собираются только из `result.json`.

## Проверка артефакта и отчёт

Канонические тексты, профили и лимиты — в [`checks/corpus/can-corpus.json`](../../checks/corpus/can-corpus.json). Проверка одного файла и сборка записи:

```bash
python3 -I -B checks/corpus.py artifact --scenario CAN-01 --path CASE/work/pelican.svg --json
python3 -I -B checks/corpus.py report --case CASE --scenario CAN-01 --json [--shot-dir CASE/shots]
python3 -I -B checks/corpus.py health --config PROFILE [--json]
```

Положительные и дефектные фикстуры: `python3 -I -B checks/corpus.py selftest --browser` (нужен Playwright). В CI браузерная часть должна исполняться, а не пропускаться (`V13-B04`/`F8`).

## CAN

Все сценарии требуют CLI-код 0 и штатный `finish`. Проверка артефакта независима от исхода CLI. Каждый незавершённый прогон классифицируется: внешняя ошибка / лимит шагов с кодами ошибок протокола / дефект артефакта.

| ID | Файл | Проверка артефакта и протокола |
|---|---|---|
| `CAN-01` | `pelican.svg` | SVG разбирается как XML, `rsvg-convert` рендерит PNG, поиск и чтение файла подтверждены. |
| `CAN-02` | `ogre.html` | Автономный HTML в Chromium: JS-ошибок и внешних запросов 0, патруль переключается в обе стороны, факел меняется со временем; SVG или Canvas. |
| `CAN-03` | `analog_clock.html` | Chromium: числа 1–12, изменение Canvas менее чем за секунду, смена темы; JS-ошибок и внешних запросов 0. |

## REPO и делегирование

| ID | Проверка |
|---|---|
| `REPO-02` | Реальный патч, 8/8. [Точка входа](../../checks/real_scenario_patch.py) |
| `REPO-03` | Self-dev, 12/12. [Точка входа](../../checks/self_dev_scenario.py) |
| `REPO-04` | Code action, 7/7, патч на диске и **фактический** scope изоляции: `netns_inode` сценария ≠ inode раннера ⇒ `namespace=true`; иначе документированное ограничение. [Точка входа](../../backend/scripts/code_action_scenario.py) |
| `REPO-05` | Живой Promptfoo, backlog v2 по JSON Schema. Node.js `^22.22.2 || ^24.15.0 || >=26` (promptfoo 0.127.0); фиксировать версии Node/Promptfoo, модель, лимит вывода. [Сценарий](../../deploy/promptfoo/backlog-is-json.yaml) |
| `REPO-06` | Живой role eval с рабочим и ошибочным репозиториями. [Команда](../../scripts/run-live-acceptance.sh) |
| `SMOKE-MINI` | `spawn → read → finish → wait_children`, единственное чтение ожидаемого файла ребёнком, цитата в финальном summary. |

## Матрица стенда

Исполняемый рецепт — `scripts/run-bench-matrix.sh WORK_DIR --sha SHA [--print-plan]`: `git archive` снимки, `engine-src`, `TMPDIR` wheel-сьюта на диск (не tmpfs), apparmor/userns для нативных Electron/Tauri, PostgreSQL, `REPO-05` с поддерживаемым Node. Полная матрица и живые прогоны — только на `amazon-kokoleka`; CI — `acceptance.yml`, `nightly.yml`, `release-desktop.yml`.
