# Sqwidix v0.1.3 — результаты бенчмарков

**Статус на 10 декабря 2026 года.** База v0.1.2 зафиксирована и проверена; живые прогоны v0.1.3 ещё не начаты. Ниже — сводка базы, далее — шаблон журнала v0.1.3.

## База v0.1.2

| Проверка | Записанный результат |
|---|---|
| Корпус `CAN-01..03`, два профиля | Две полные попытки (`a40e344`, `668cbba`) и один диагностический повтор. На `668cbba`: 4/6 финишей, 2 остановки по `steps` с валидными артефактами; `CAN-02` mini — внешний `HTTP 524` (3 попытки, `usage_uncertain`). |
| `REPO-02..06` | rc=0; `REPO-04` — `namespace=false`, `network_disabled=false`, `python-socket-denial`. |
| `SMOKE-MINI` | rc=0, `finish`, 12 с, 0 ошибок протокола, 1 ребёнок, 1 чтение, цитата фикстуры. |
| Матрица стенда | 10/10 сьютов rc=0 на `dad4c64`. |
| CI | `acceptance.yml` и `nightly.yml` с реальным live-job зелёные на `dad4c64`. |
| Выпуск | Тег `v0.1.2` (`668951b` → `dad4c64`); черновик: 18 вложений, `14/14 OK`, `cosign verify-blob: Verified OK`. |

Подробные записи, причины остановок и все попытки — в [журнале v0.1.2](../sqwidix-v0.1.2/BENCHMARK-RESULTS.md).

### Ключевые строки корпуса v0.1.2 (финальный кандидат `668cbba`)

| Сценарий, профиль | CLI | Stop reason | Шаги, ошибки, токены | Артефакт |
|---|---|---|---|---|
| `CAN-01`, model | 1 | `steps` | 9, 3, 35 003 / 16 936 | SVG — ok |
| `CAN-02`, model | 0 | `finish` | 8, 4, 38 040 / 18 956 | ogre.html — ok |
| `CAN-03`, model | 1 | `steps` | 9, 4, 38 832 / 8 784 | analog_clock.html — ok |
| `CAN-01`, mini | 0 | `finish` | 6, 2, 17 564 / 15 334 | SVG — ok |
| `CAN-02`, mini | 1 | `model_error` (524) | 0, 0, 0 / 0, unknown=1 | нет |
| `CAN-03`, mini | 0 | `finish` | 8, 2, 26 892 / 13 935 | analog_clock.html — ok |

Наблюдаемая причина остановок по `steps`: DSML-нативные вызовы модели, плоский `write` без `params` и JSON с неэкранированными переносами строк — 3–4 коррекции, плюс повторная самопроверка. Это вход `V13-P1`.

## Журнал v0.1.3

### `V13-P0` — машинный `summary` на сохранённых кейсах v0.1.2

10.12.2026, стенд `amazon-kokoleka`, каталоги `~/sqwidix-v012/p3.out/{corpus,corpus2,corpus2-retry}`. Команда: `checks/corpus.py summary --root <каталог>` (копия файла на стенде, код ветки `v0.1.3-work`). Таблица ниже — дословный вывод `summary`, собранный только из `result.json`; 13 строк. `artifact_reason` — значение, записанное в `result.json` до офлайн-перепроверки (`browser_unavailable` у двух кейсов `CAN-03` первой попытки), как требует пункт 4 фазы P0.

| case | sha | scenario | profile | variant | captured_at | cli_exit | stop_reason | protocol_errors | artifact_passed | artifact_reason | steps | input_tokens | output_tokens | unknown_usage_calls |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| model-CAN-01-100937 | a40e344 | CAN-01 | model | canonical | 2026-12-10T10:09:38.220598+00:00 | 0 | finish | 4 | yes | ok | 7 | 23041 | 2253 | 0 |
| model-CAN-02-101010 | a40e344 | CAN-02 | model | canonical | 2026-12-10T10:10:10.777600+00:00 | 1 | model_error | 0 | no | missing_artifact | 0 | 0 | 0 | 1 |
| model-CAN-03-101216 | a40e344 | CAN-03 | model | canonical | 2026-12-10T10:12:16.586669+00:00 | 1 | steps | 3 | no | browser_unavailable | 9 | 39543 | 7038 | 0 |
| model+mini-CAN-01-101337 | a40e344 | CAN-01 | model+mini | canonical | 2026-12-10T10:13:37.492197+00:00 | 0 | finish | 2 | yes | ok | 5 | 21778 | 4431 | 0 |
| model+mini-CAN-02-101431 | a40e344 | CAN-02 | model+mini | canonical | 2026-12-10T10:14:31.846011+00:00 | 1 | model_error | 0 | no | missing_artifact | 0 | 0 | 0 | 1 |
| model+mini-CAN-03-101637 | a40e344 | CAN-03 | model+mini | canonical | 2026-12-10T10:16:37.695391+00:00 | 1 | steps | 4 | no | browser_unavailable | 9 | 33585 | 12940 | 0 |
| model-CAN-01-102900 | 668cbba | CAN-01 | model | canonical | 2026-12-10T10:29:01.008029+00:00 | 1 | steps | 3 | yes | ok | 9 | 35003 | 16936 | 0 |
| model-CAN-02-103145 | 668cbba | CAN-02 | model | canonical | 2026-12-10T10:31:46.022441+00:00 | 0 | finish | 4 | yes | ok | 8 | 38040 | 18956 | 0 |
| model-CAN-03-103456 | 668cbba | CAN-03 | model | canonical | 2026-12-10T10:34:57.107701+00:00 | 1 | steps | 4 | yes | ok | 9 | 38832 | 8784 | 0 |
| model+mini-CAN-01-103628 | 668cbba | CAN-01 | model+mini | canonical | 2026-12-10T10:36:28.341001+00:00 | 0 | finish | 2 | yes | ok | 6 | 17564 | 15334 | 0 |
| model+mini-CAN-02-103901 | 668cbba | CAN-02 | model+mini | canonical | 2026-12-10T10:39:02.073374+00:00 | 1 | model_error | 0 | no | missing_artifact | 0 | 0 | 0 | 1 |
| model+mini-CAN-03-104107 | 668cbba | CAN-03 | model+mini | canonical | 2026-12-10T10:41:08.010672+00:00 | 0 | finish | 2 | yes | ok | 8 | 26892 | 13935 | 0 |
| model+mini-CAN-02-104529 | 668cbba | CAN-02 | model+mini | canonical | 2026-12-10T10:45:29.238877+00:00 | 1 | model_error | 0 | no | missing_artifact | 0 | 0 | 0 | 1 |

Сверка `K4`: все 13 строк совпали с журналом v0.1.2 по полям `case, sha, scenario, profile, cli_exit, stop_reason, protocol_errors, steps, input_tokens, output_tokens, unknown_usage_calls, artifact_reason` — 0 расхождений. Отдельно подтверждены: `unknown=1` — 4 строки, `missing_artifact` — 4, `browser_unavailable` — 2. Исходные `result.json` (13 файлов) и ожидаемые строки сохранены в `harness/tests/fixtures/corpus_v012/`, регрессия закреплена тестом `test_summary_reproduces_the_thirteen_row_v012_journal`.

### `V13-P1` — живые диагностические прогоны точных коррекций

10.12.2026, стенд `amazon-kokoleka`, SHA `c9caf4c`, лимиты `seconds = 240`, `steps = 8`, маршрут `opencode/deepseek-v4.1-flash-1017`. Перед прогонами — явная проверка генерации `doctor --offline --test-generation --json`: `/models` доступен, Model ID найден, финальный текст получен. Health gate `corpus.py health`: `ok`, `model_listed`, HTTP 200. Выбраны два сценария, которые в v0.1.2 упирались в лимит шагов (3–4 ошибки протокола).

| case | sha | scenario | profile | variant | captured_at | cli_exit | stop_reason | protocol_errors | artifact_passed | artifact_reason | steps | input_tokens | output_tokens | unknown_usage_calls |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| model-CAN-01-144733 | c9caf4c | CAN-01 | model | canonical | 2026-12-10T14:47:33.326631+00:00 | 0 | finish | 2 | yes | ok | 5 | 14910 | 6217 | 0 |
| model-CAN-03-144852 | c9caf4c | CAN-03 | model | canonical | 2026-12-10T14:48:52.917956+00:00 | 0 | finish | 2 | no | browser_unavailable | 6 | 21312 | 5138 | 0 |

- `K2`: 2 ошибки протокола в каждом прогоне (цель ≤ 2). В обоих наборах деталей: `финальный ответ должен содержать один JSON-объект` и `лишние поля: content, path` — то есть DSML больше не повторился, а плоский `write` получил адресную подсказку и был исправлен первым же следующим ходом.
- `K3`: 5 и 6 шагов (цель ≤ 8) против 9 в v0.1.2 на тех же сценариях.
- `CAN-03` в первичной записи — `browser_unavailable`: в venv прогона нет Playwright. Повторная офлайн-проверка тем же артефактом (`BROWSER_PYTHON=~/bench-tools/pw-venv/bin/python`) дала `passed=true`, `reason=ok`, `frame_changes=5`; файл `model-CAN-03-144852/result-recheck.json` сохранён рядом, исходная запись не заменена.
- Строгость не менялась: плоский `write` по-прежнему ошибка (`flat_write_valid_json.txt` → `invalid_schema`), действия из рассуждений не исполняются, коррекция — шаг. Тесты `tests/test_v012_replies.py` (36) и `tests/test_loop.py` зелёные; полный набор harness на стенде — 2511 passed, 6 skipped (три причины: Playwright, установленный wheel, Rust supervisor).

**Ожидается.** Целевые KPI: `K1` 6/6 финишей, `K2` ≤ 2 ошибки протокола на прогон, `K3` ≤ 8 шагов. Протокол записи:

- Все прогоны — на стенде `amazon-kokoleka`, UTC, SHA кандидата. `unknown=1` — запрос без ответа и без подтверждённого расхода.
- Перед живым корпусом — один явный запрос проверки генерации (`doctor --test-generation`) и health gate провайдера перед каждым прогоном.
- Строки: SHA/UTC, сценарий/профиль/вариант, CLI-код, stop reason, шаги, ошибки протокола, токены, артефакт и итог проверки, путь лога. Машинная сводка — `checks/corpus.py summary`; ручная правка цифр не допускается.
- Каждая попытка и каждый диагностический повтор — отдельная строка. Валидный артефакт при неуспешном CLI фиксируется отдельно.
- Цель: 6/6 финишей в каноническом корпусе; незавершённый прогон классифицируется с причиной и шагами.

### Журнал v0.1.3 — таблица

| UTC, SHA, запуск | Сценарий, профиль, вариант | CLI-код / stop reason / секунды | Шаги / ошибки / токены | Артефакт и итог проверки | Лог |
|---|---|---|---|---|---|
| Ожидается | `CAN-01..03` × два профиля | — | — | — | — |
| Ожидается | `REPO-02..06`, `SMOKE-MINI` | — | — | — | — |
| Ожидается | матрица, апгрейд/откат, CI, черновик | — | — | — | — |

### Сравнительный охват

Hermes — исторические результаты v0.1.1 (данные 08.12.2026, маршрут `https://api.minimax.chat/v1`, модель MiniMax-M4): `CAN-01` — валидный XML и PNG 800×640; `CAN-02` — таймаут CLI; `CAN-03` — HTTP 429 (`2056`). Второй исторический маршрут `deepseek-bridge/deepseek-v4.1-flash:free` — HTTP 429 во всех трёх. Условия отличаются от Sqwidix, сравнение скорости не приводится.

Gemini — живой прогон исключён решением владельца (для v0.1.1: preflight CLI 0.72.1, код 41, запрос авторизации). Живой прогон в v0.1.3 — только при отдельном решении и доступе.
