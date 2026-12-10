# Sqwidix v0.1.3 — корпус бенчмарков

## Как запускать

1. Зафиксировать SHA, исходные тексты, CLI-флаги и два профиля: только `[model]` и `[model] + [model.mini]`. Использовать согласованный ZakAPI `opencode/deepseek-v4.1-flash-1017`. Ключ брать из настроенного файла на стенде (вне git, `0600`).
2. Перед живыми прогонами — один явный запрос проверки генерации: `harness doctor --offline --test-generation --json` (маршрут, Model ID, финальный текст). Затем запускать `sqwidix run --non-interactive` с JSON-отчётом, в отдельном рабочем каталоге для каждой попытки. Исходный текст — из [канонического корпуса](../../checks/corpus/can-corpus.json). Лимиты сравнения — `seconds = 240`, `steps = 8`, как у исходных вариантов v0.1.1; `[model] timeout = 230`, `max_output_tokens = 16384` по умолчанию.
3. Основной вход — одна команда:

```bash
checks/run_corpus.sh SOURCE_DIR KEY_PROFILE OUT_ROOT [--profile model|model+mini] [--scenario CAN-01..CAN-03] [--retry-failed]
```

Она обходит профили и сценарии, выполняет health gate провайдера перед каждым прогоном (`GET /models`, ограниченное время), создаёт каталог кейса, кладёт `run.json` и `result.json`, в конце вызывает `checks/corpus.py summary` и печатает сводку. Одиночный сценарий — `checks/run_can.sh`, smoke делегирования — `checks/run_smoke.sh`.
4. Если внешняя причина подтверждена и согласованный бюджет позволяет, повторить исходный вариант один раз после восстановления провайдера. Если найден дефект Sqwidix, исправить и перезапустить затронутый сценарий на новом SHA. Каждый диагностический вариант и каждый повтор получают отдельную запись. Для релизного зачёта нужны успешные исходные варианты на финальном коде.
5. Исторические результаты Hermes использовать с их фактическим маршрутом и причиной остановки. Отразить статус Gemini по решению владельца. [Условия v0.1.2](../sqwidix-v0.1.2/BENCHMARK-RESULTS.md)

## Проверка артефакта и отчёт

Канонические тексты, профили и лимиты закреплены в [`checks/corpus/can-corpus.json`](../../checks/corpus/can-corpus.json). Проверка одного файла и сборка записи:

```bash
python3 -I -B checks/corpus.py artifact --scenario CAN-01 --path CASE/work/pelican.svg --json
python3 -I -B checks/corpus.py report --case CASE --scenario CAN-01 --json [--shot-dir CASE/shots]
python3 -I -B checks/corpus.py summary --root OUT_ROOT --json
```

`summary` собирает журнал из каталогов кейсов: SHA, сценарий, профиль, CLI-код, stop reason, ошибки протокола, артефакт, шаги, токены, `unknown`. Он обязан совпадать с фактическими `result.json`; ручная правка цифр не допускается. Положительные и дефектные фикстуры: `python3 -I -B checks/corpus.py selftest --browser` (нужен Playwright). В CI браузерная часть должна исполняться, а не пропускаться (`V13-B04`).

## CAN

Все сценарии требуют CLI-код 0 и штатный `finish`. Проверка артефакта выполняется независимо от исхода CLI. Цель v0.1.3 — **6 из 6 финишей на фиксированных лимитах**; каждый незавершённый прогон классифицируется (внешняя ошибка / лимит шагов с кодами ошибок протокола / дефект артефакта).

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
| `REPO-04` | Code action, 7/7, патч на диске и **фактический** scope сетевой изоляции: namespace-проверка или документированное ограничение. [Точка входа](../../backend/scripts/code_action_scenario.py) |
| `REPO-05` | Живой Promptfoo, backlog v2 проходит JSON Schema. Требуется Node.js `^22.22.2 || ^24.15.0 || >=26` (promptfoo 0.127.0); фиксировать версии Node и Promptfoo, модель и лимит вывода. [Сценарий](../../deploy/promptfoo/backlog-is-json.yaml) |
| `REPO-06` | Живой role eval с рабочим и ошибочным репозиториями. [Команда](../../scripts/run-live-acceptance.sh) |
| `SMOKE-MINI` | `spawn → read → finish → wait_children`, единственное чтение ожидаемого файла дочерним агентом, цитата в финальном summary. |

## Матрица стенда

Рецепт — исполняемый (`scripts/run-bench-matrix.sh`): чистые snapshot из `git archive`, `desktop_engine` из отдельной копии `engine-src` (дерево исходников не загрязняется `build/`), `TMPDIR` wheel-сьюта на диск (не tmpfs), apparmor/userns для нативных Electron/Tauri. Полная матрица и живые прогоны — только на `amazon-kokoleka`; CI — `acceptance.yml`, `nightly.yml`, `release-desktop.yml`.
