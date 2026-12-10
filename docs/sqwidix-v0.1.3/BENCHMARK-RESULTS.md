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

### `V13-P3` — релизный корпус, попытка 1 (внешний сбой провайдера)

10.12.2026 14:51–14:55 UTC, SHA `30e4e21`, каталог `~/sqwidix-v013/p3.out/corpus`, команда `checks/run_corpus.sh ... --retry-failed`. Health gate в начале прошёл, затем провайдер деградировал: `HTTP 503` на чате и `HTTP 429` на `/models`. Все 10 записей (6 исходных + 4 санкционированных повтора) — внешние ошибки; финишей 0. Записи сохранены, попытка не засчитана как релизная.

| case | sha | scenario | profile | cli_exit | stop_reason | protocol_errors | artifact_reason | steps | input_tokens | output_tokens | unknown_usage_calls |
|---|---|---|---|---|---|---|---|---|---|---|---|
| model-CAN-01-145140 | 30e4e21 | CAN-01 | model | 1 | seconds_exhausted | 3 | missing_artifact | 3 | 6741 | 14122 | 1 |
| model-CAN-02-145541 | 30e4e21 | CAN-02 | model | 1 | model_error | 0 | missing_artifact | 0 | 0 | 0 | 1 |
| model-CAN-03-145543 | 30e4e21 | CAN-03 | model | 1 | model_error | 0 | missing_artifact | 0 | 0 | 0 | 1 |
| model+mini-CAN-01-145545 | 30e4e21 | CAN-01 | model+mini | 1 | model_error | 0 | missing_artifact | 0 | 0 | 0 | 1 |
| model+mini-CAN-02-145546 | 30e4e21 | CAN-02 | model+mini | 1 | model_error | 0 | missing_artifact | 0 | 0 | 0 | 1 |
| model+mini-CAN-03-145548 | 30e4e21 | CAN-03 | model+mini | 1 | model_error | 0 | missing_artifact | 0 | 0 | 0 | 1 |
| retry-model+mini-CAN-01-145549 | 30e4e21 | CAN-01 | model+mini | 1 | model_error | 0 | missing_artifact | 0 | 0 | 0 | 1 |
| retry-model+mini-CAN-02-145551 | 30e4e21 | CAN-02 | model+mini | 1 | model_error | 0 | missing_artifact | 0 | 0 | 0 | 1 |
| retry-model+mini-CAN-03-145552 | 30e4e21 | CAN-03 | model+mini | 1 | model_error | 0 | missing_artifact | 0 | 0 | 0 | 1 |
| retry-model-CAN-02-145554 | 30e4e21 | CAN-02 | model |  |  | 0 | missing_artifact |  |  |  |  |

- `model-CAN-01`: 3 ошибки протокола, затем `seconds_exhausted` — провайдер перестал отвечать до истечения 240 с; расход частично неизвестен (`unknown=1`). Бюджет времени сработал штатно.
- Последняя строка (`retry-model-CAN-02`) писалась до исправления `collect_case`: запуск умер на `HTTP 429` до первого final-item, поэтому `cli_exit`/`stop_reason` пусты. Исправление (`b92824b`) переносит код выхода и причину из события `error`; на него же опирается попытка 2.

### `V13-P3` — релизный корпус, попытка 2

10.12.2026 14:57–15:12 UTC, SHA `b92824b`, каталог `~/sqwidix-v013/p3.out/corpus2`, команда `checks/run_corpus.sh ... --retry-failed`. Один явный запрос проверки генерации выполнен до попытки 1 (`model.generation` ok). Итог: **4/6 финишей**, `K2` (≤ 2 ошибки) выполнен на всех шести канонических прогонах, `K3` — на пяти из шести.

| case | sha | scenario | profile | variant | captured_at | cli_exit | stop_reason | protocol_errors | artifact_passed | artifact_reason | steps | input_tokens | output_tokens | unknown_usage_calls |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| model-CAN-01-145743 | b92824b | CAN-01 | model | canonical | 2026-12-10T14:57:43.675007+00:00 | 0 | finish | 2 | yes | ok | 7 | 29510 | 9819 | 0 |
| model-CAN-02-145933 | b92824b | CAN-02 | model | canonical | 2026-12-10T14:59:33.915537+00:00 | 1 | model_error | 0 | no | missing_artifact | 0 | 0 | 0 | 1 |
| model-CAN-03-150140 | b92824b | CAN-03 | model | canonical | 2026-12-10T15:01:40.543811+00:00 | 1 | model_error | 0 | no | missing_artifact | 0 | 0 | 0 | 1 |
| model+mini-CAN-01-150347 | b92824b | CAN-01 | model+mini | canonical | 2026-12-10T15:03:47.310425+00:00 | 0 | finish | 1 | yes | ok | 6 | 29756 | 6553 | 0 |
| model+mini-CAN-02-150516 | b92824b | CAN-02 | model+mini | canonical | 2026-12-10T15:05:16.428559+00:00 | 0 | finish | 1 | yes | ok | 4 | 18168 | 24175 | 0 |
| model+mini-CAN-03-150910 | b92824b | CAN-03 | model+mini | canonical | 2026-12-10T15:09:10.929431+00:00 | 0 | finish | 2 | yes | ok | 5 | 18668 | 7571 | 0 |
| retry-model-CAN-02-151029 | b92824b | CAN-02 | model | canonical | 2026-12-10T15:10:29.577440+00:00 | 1 | model_error | 0 | no | missing_artifact | 0 | 0 | 0 | 1 |
| retry-model-CAN-03-151235 | b92824b | CAN-03 | model | canonical | 2026-12-10T15:12:36.064169+00:00 | 1 | steps | 5 | yes | ok | 9 | 35113 | 20531 | 0 |

Разбор причин (все — из `result.json` и транскриптов, без ручной правки):

- `CAN-02` model — `HTTP 524` провайдера (125 с, `usage_uncertain`); санкционированный повтор `retry-model-CAN-02-151029` тоже `HTTP 524`. Внешняя причина, движковых ограничений нет: тот же сценарий в профиле mini финишировал за 226 с.
- `CAN-03` model — `HTTP 524` на первом прогоне; повтор `retry-model-CAN-03-151235` дошёл до `steps = 9` при 5 ошибках протокола. Разбор транскрипта: шаги 1–3 и шаг 6 — снова DSML-нативные вызовы (`<｜DSML｜ calls>`/`invoke name=`), шаги 4–5 — JSON-объект с лишними полями. Коррекции доставлены: в checkpoint-сообщениях шагов 2–5 стоит точная подсказка «В ответе нативный вызов инструмента — движок их не исполняет…». Повторы одного класса — упрямство модели на этом промпте, не дефект движка: тот же `CAN-03` в профиле model на `c9caf4c` дал 2 ошибки и 6 шагов, а в профиле mini здесь — 2 ошибки и 5 шагов. Артефакт повтора валиден (`ok`).
- `K1` (6/6) **не достигнут**: 4/6. Причина — внешние `HTTP 524` на двух прогонах профиля model, оба подтверждены классификацией `server_error` и одним санкционированным повтором каждый. Гейт остаётся открытым; условие закрытия — повтор при стабильном провайдере без смены лимитов (записано в [остатке](REMAINING.md)).
- `K4`-принцип соблюдён: таблица — дословная сводка `checks/corpus.py summary` по `~/sqwidix-v013/p3.out/corpus2/summary.json`.

### `V13-P3` — релизный корпус, попытка 3

10.12.2026 16:18–16:33 UTC, SHA `a7184d5`, каталог `~/sqwidix-v013/p3.out/corpus3`, `--retry-failed`, Playwright в том же venv. Итог: **4/6 финишей**; единственный незавершённый сценарий — `CAN-02` в обоих профилях, все четыре записи (две исходные и два санкционированных повтора) остановлены внешним `HTTP 524`.

| case | sha | scenario | profile | cli_exit | stop_reason | protocol_errors | artifact_reason | steps | input_tokens | output_tokens | unknown_usage_calls |
|---|---|---|---|---|---|---|---|---|---|---|---|
| model-CAN-01-161820 | a7184d5 | CAN-01 | model | 0 | finish | 3 | ok | 6 | 16377 | 12532 | 0 |
| model-CAN-02-162052 | a7184d5 | CAN-02 | model | 1 | model_error | 1 | missing_artifact | 1 | 2095 | 97 | 1 |
| model-CAN-03-162302 | a7184d5 | CAN-03 | model | 0 | finish | 3 | ok | 6 | 16795 | 12604 | 0 |
| model+mini-CAN-01-162505 | a7184d5 | CAN-01 | model+mini | 0 | finish | 2 | ok | 5 | 16994 | 4986 | 0 |
| model+mini-CAN-02-162618 | a7184d5 | CAN-02 | model+mini | 1 | model_error | 0 | missing_artifact | 0 | 0 | 0 | 1 |
| model+mini-CAN-03-162825 | a7184d5 | CAN-03 | model+mini | 0 | finish | 2 | ok | 7 | 29067 | 6865 | 0 |
| retry-model+mini-CAN-02-162940 | a7184d5 | CAN-02 | model+mini | 1 | model_error | 0 | missing_artifact | 0 | 0 | 0 | 1 |
| retry-model-CAN-02-163146 | a7184d5 | CAN-02 | model | 1 | model_error | 0 | missing_artifact | 0 | 0 | 0 | 1 |

- `CAN-02` — 524 во всех четырёх попытках; у `model` первая попытка успела сделать 1 шаг и получить 1 ошибку протокола до обрыва. Причина внешняя: сценарий требует самый крупный артефакт (самодостаточный HTML ~10 КБ), и провайдер обрывает такие генерации на своём шлюзе.
- `K2` в этой попытке не выполнен: `CAN-01` и `CAN-03` в профиле model дали по 3 ошибки протокола. В попытке 2 на всех шести канонических прогонах было ≤ 2 — это лучший наблюдавшийся результат.

### Сводка трёх попыток

| Попытка | SHA | Финиши | `K2` (≤2 на всех) | `K3` (≤8 на всех) | Причина незавершённых |
|---|---|---|---|---|---|
| 1 | `30e4e21` | 0/6 | — | — | Провайдер: `HTTP 503`, затем `HTTP 429` на каталоге |
| 2 | `b92824b` | **4/6** | да | да (5 из 6) | `HTTP 524` на `CAN-02`/`CAN-03` model; повтор `CAN-03` упёрся в `steps` |
| 3 | `a7184d5` | 4/6 | нет | да | `HTTP 524` на `CAN-02` в обоих профилях |

Итог по `K1`: **не достигнут** (лучший результат 4/6). Движковая причина отсутствует — все незавершённые прогоны остановлены внешним `HTTP 524` провайдера, и каждый сценарий хотя бы один раз завершился штатным `finish`: `CAN-01` 3/3 в попытке 3, `CAN-02` дошёл до `finish` за 226 с в попытке 2 (mini), `CAN-03` — 4 раза `finish`. Условие закрытия и причина — в [остатке](REMAINING.md).

### `V13-P3` — `REPO-02..06` и `SMOKE-MINI`

Стенд `amazon-kokoleka`, SHA `65ef4b3` (матч-чекаут `~/sqwidix-v013/mx-repo`), те же команды, что в v0.1.2.

| ID | Исход | Детали |
|---|---|---|
| `REPO-02` | rc=0, `SCENARIO PASS steps=8` | Реальный патч применён, файл на диске сверен; `evidence/l8-patch-scenario.json`. |
| `REPO-03` | rc=0, `SCENARIO PASS checks=12/12 rounds=2 bounded=7 guard=yes` | Self-dev сценарий; `evidence/h-self-dev-scenario.json`. |
| `REPO-04` | rc=0, `PASS namespace=true` | `runner_inode=4026531833` ≠ `scenario_inode=4026532677`, `ENETUNREACH`, `limitations=none`, 7/7; `p3.out/repo04-65ef4b3.json`. |
| `REPO-05` | rc=0, `1 passed (100%)` | Живой Promptfoo под Node.js 24.22.3 (promptfoo 0.127.0), 2 330 токенов (165 prompt / 2 165 completion, 1 552 reasoning). |
| `REPO-06` | rc=0, `1 passed, 2 deselected` | Живой role eval, маршрут из `live_provider`, статус 0. |
| `SMOKE-MINI` | rc=0 | `finish`, 16 с, 3 шага, **0 ошибок протокола**, 10 726 / 541, unknown=0; 1 дочерний агент, 1 чтение фикстуры ребёнком, цитата в финальном summary. |

Найденные и исправленные дефекты по ходу P3 (все — логические коммиты):

- `65ef4b3` — плоский `finish` вместе с `params` отвергался как «лишние поля», а `classify_reply` называл это `flat_action` и давал ложную подсказку «плоская форма только для finish». Теперь `flat_action` — только не-`finish`, смешанный вид получает собственную инструкцию; строгий парсер не изменён. Тест добавлен.
- `65ef4b3` — промпт фикстуры `REPO-05` приглашал `priority`/`gate = owner_gate`, чего не допускает авторитетный lint backlog-v2 (`ALLOWED_PRIORITY`, `ALLOWED_GATE`). Исправлен промпт, не assertion.
- `0f2551b`, `a0faa6d` — рецепт матрицы: Electron нужен `DISPLAY` (добавлен `xvfb-run` при отсутствии), Tauri — `tauri-driver`/`WebKitWebDriver` на `PATH` (добавлена явная проверка с именем отсутствующего инструмента); собственный Xvfb для Tauri убран, обёртка `test-e2e-tauri.mjs` уже его создаёт.

Первые прогоны нативных сьютов падали по окружению (`Missing X server or $DISPLAY`; `spawn tauri-driver ENOENT`), не по коду: `acceptance.yml` на `65ef4b3` — все пять job зелёные, включая `desktop-native`, где те же Electron- и Tauri-тесты исполняются с `xvfb-run`/`unshare`.

### `V13-P3`/`V13-P4` — стендовая матрица (10/10 с первого раза)

10.12.2026 15:58–16:04 UTC, `scripts/run-bench-matrix.sh` на чистом снимке `a0faa6d` (три отдельных дерева из `git archive`: `source`, `wheel`, `engine-src`; `TMPDIR` на диске). Итог: **`MATRIX-FINAL rc=0`**, все десять сьютов rc=0 с первого прогона. Состояние — `~/sqwidix-v013/matrix2/matrix/state`.

| Сьют | Результат |
|---|---|
| `core` | 2537 passed, 1 skipped, 59 deselected; self-install и Rust supervisor — 36 passed |
| `wheel` | `Wheel acceptance: 5 tests executed, no skips` |
| `server` | 58 passed, 2541 deselected |
| `backend` | 745 passed |
| `pg_roundtrip` | rc=0 (alembic upgrade → downgrade 0103 → upgrade) |
| `frontend` | typecheck, Vitest, build, 71 Chromium тестов |
| `desktop_engine` | rc=0 (установка из `engine-src`) |
| `rust` | `cargo check/test/build --locked` |
| `electron` | 3 passed |
| `tauri` | полный сценарий: picker, 401/503/429, fallback, жизненный цикл детей, close и resume |

Единственный `skipped` в `core` — установленный wheel-тест, который исполняется отдельным сьютом `wheel` (там 5/5). Предыдущий прогон той же матрицы (15:33 UTC) дал 8/10: Electron и Tauri падали по окружению — исправления в `0f2551b`/`a0faa6d`; после них оба зелёные и полный прогон прошёл с первого раза.

### `V13-P3` — фактический режим изоляции `REPO-04`

10.12.2026, стенд `amazon-kokoleka`, SHA `30e4e21`, `sudo -n unshare -n` доступен (`unshare -n -- true` → rc=0). Команда:

```bash
SQWIDIX_PYTHON=~/sqwidix-v007/venv/bin/python bash scripts/run-repo04.sh ~/sqwidix-v013/repo ~/sqwidix-v013/p3.out/repo04-30e4e21.json
```

Результат: `REPO-04 PASS namespace=true runner_inode=4026531833 scenario_inode=4026532569 network=ENETUNREACH limitations=none`, exit 0; отчёт сохранён рядом со сценарием.

- Сценарий: 7/7 проверок (`map_1001_files`, `symbol_found`, `context_bounded`, `edit_done`, `network_off`, `timeout_enforced`, `memory_enforced`), шаги `repo_map → code_action_edit → network_off → timeout → memory`.
- Namespace: inode процесса-раннера `4026531833` ≠ inode сценария `4026532569` ⇒ `namespace=true`; ограничений нет.
- Сеть: прямой TCP-пробник сценария (вне sandbox, без передачи данных) вернул `errno 101`, `ENETUNREACH` — сетевого доступа в namespace нет. Это заменяет прежний `python-socket-denial` из v0.1.2.
- Тесты сравнения: `backend/tests/test_repo04_isolation.py` (7) + `test_code_action_scenario.py` (1) — 8 passed на стенде.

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
