# Sqwidix v0.1.3 — реестр функций и возможностей

Каждая функция v0.1.3: что делает, зачем, интерфейс, тесты, приёмка. Ничего из списка не меняет лимиты корпуса и не ослабляет протокол.

## F1. Точные коррекции протокола (движок)

**Что.** При отклонённом финальном ответе модель получает подсказку, называющую конкретное нарушение, а не общее «неверный JSON».

**Почему.** В v0.1.2 3–4 шага уходили на повторяющиеся отказы одного класса (DSML-вызовы, плоский `write`, неэкранированные переносы). Точная подсказка должна снизить число повторных ошибок (`K2`).

**Интерфейс (внутренний).**

```python
# harness/src/harness/loop.py
def classify_reply(text: str) -> str:
    """native_call | control_chars | flat_action | other"""

def protocol_correction(code: str, error: str, finish_reason: str | None,
                        reply_text: str = "") -> str:
    ...
```

Классы:

| Класс | Признак | Текст коррекции (lead) |
|---|---|---|
| `native_call` | `<｜DSML｜`, `tool_calls`, `invoke name=` | «В ответе нативный вызов инструмента — движок их не исполняет. Ответ — ровно один JSON action/params текстом.» |
| `control_chars` | `json.JSONDecodeError` с «Invalid control character» | «В строке JSON неэкранированные переносы; внутри content перенос строки — `\n`.» |
| `flat_action` | `ProtocolError` «лишние поля» при действии кроме `finish` | «Плоская форма допустима только для finish; write/read и остальные требуют params.» |

**Инварианты.** Классификация читает только текст ответа и не исполняет его. Коррекция — обычный шаг. Код ошибки (`invalid_json`/`invalid_schema`) не меняется.

**Тесты.** Фикстуры `harness/tests/fixtures/v012_replies/*.txt` (точные ответы из сессий v0.1.2: DSML search/write/read, плоский write с переносами, плоский write валидного JSON, обрыв `length`); для каждой — `parse_action` даёт ожидаемый код, `protocol_correction` — ожидаемую подстроку; коррекция по-прежнему считается шагом (`test_empty_final_gets_a_short_correction_that_counts_as_a_step`); сохранены запреты: плоский `write` — ошибка, поддельное действие из рассуждений не исполняется.

**Приёмка.** `K2`: ≤ 2 ошибки протокола на канонический прогон в P3; тесты зелёные.

## F2. «Проверь один раз и заверши» (промпт)

**Что.** Системное сообщение явно ограничивает самопроверку: после записи — одно проверочное действие и `finish` с ограничениями.

**Почему.** В v0.1.2 после исправлений модель делала 2–4 grep/read подряд, и бюджет шагов кончался до финиша.

**Интерфейс.** Строка в `system_prompt` (и в `ACTION_RESPONSE_FORMAT`, если уместно):

> После записи проверь результат одним действием (read/grep) и сразу заверши `finish`, перечислив ограничения. Повторные проверки без новой информации не нужны.

**Тесты.** `test_system_prompt_documents_flat_finish_and_verification` расширяется проверкой новой фразы; живой KPI — `K3`.

## F3. `checks/corpus.py summary` (инструмент)

**Что.** Собирает журнал корпуса из каталогов кейсов.

**Почему.** Журнал v0.1.2 собирался руками; перенос цифр в отчёт — источник расхождений (`V13-B07`).

**Интерфейс.**

```bash
python3 -I -B checks/corpus.py summary --root OUT_ROOT [--json]
```

- Сканирует `OUT_ROOT/*/result.json`; при отсутствии `result.json` — строка с пометкой `missing_result`.
- Поля строки: `case`, `sha`, `scenario`, `profile`, `variant`, `captured_at`, `cli_exit`, `stop_reason`, `protocol_errors`, `artifact_passed`, `artifact_reason`, `steps`, `input_tokens`, `output_tokens`, `unknown_usage_calls`.
- Порядок — по `captured_at`, затем `case`; вывод — markdown-таблица и JSON.
- Exit 0 — все строки собраны; exit 2 — есть нечитаемые `result.json` (перечень в stderr и поле `errors`).

**Тесты.** Синтетические каталоги (включая `missing_result`, `browser_unavailable`, `unknown=1`); проверка детерминированного порядка; проверка, что `summary` на сохранённых кейсах v0.1.2 даёт 13 строк, совпадающих с журналом (`K4`).

## F4. `checks/run_corpus.sh` (оркестратор)

**Что.** Один запуск корпуса: профили × сценарии, health gate, кейсы, санкционированный повтор, итоговая сводка.

**Интерфейс.**

```bash
checks/run_corpus.sh SOURCE_DIR KEY_PROFILE OUT_ROOT \
  [--profile model|model+mini] [--scenario CAN-01|CAN-02|CAN-03] \
  [--retry-failed] [--dry-run] [--python PY] [--browser-python BP]
```

- Env: `SQWIDIX_CAN_SHA`, `SQWIDIX_CAN_SECONDS`, `SQWIDIX_CAN_STEPS`, `SQWIDIX_CAN_MODEL_TIMEOUT`, `SQWIDIX_LLM_HEALTH=0|1`, `BROWSER_PYTHON`.
- `--dry-run` — печатает план (кейсы, порядок, лимиты) без запуска.
- `--retry-failed` — после прохода повторяет только кейсы с `model_error` и подтверждённой внешней классификацией, один раз, в `OUT_ROOT/retry-*`.
- В конце — `corpus.py summary` по `OUT_ROOT` и однострочные итоги.
- Exit 0 — все кейсы `finish`; 1 — есть незавершённые; 2 — ошибка оркестрации (нет манифеста, нет health-конфига, неверные аргументы).

**Тесты.** `bash -n`; `--dry-run` на синтетическом манифесте; проверка exit 2 на неверных аргументах; живой прогон — в P3.

## F5. `checks/corpus.py health` (инструмент)

**Что.** Проверка доступности провайдера перед живым прогоном.

**Интерфейс.**

```bash
python3 -I -B checks/corpus.py health --config PROFILE [--json]
```

- Читает `[model]` профиля (`base_url`, `key_file`), `GET {base_url}/models` с `Authorization: Bearer <ключ>`, таймаут 10 с.
- Результат: `ok`, `model_listed` (если Model ID найден в каталоге), HTTP-код/ошибка.
- Exit 0 — `ok`; 1 — провайдер недоступен/не ответил; 2 — ошибка конфига/ключа.

**Тесты.** Локальный HTTP-сервер (мок): 200 со списком, 200 без модели, 500, таймаут; проверка `model_listed`.

## F6. `scripts/run-bench-matrix.sh` (стенд)

**Что.** Исполняемый рецепт полной матрицы стенда.

**Интерфейс.**

```bash
scripts/run-bench-matrix.sh WORK_DIR --sha SHA [--print-plan]
```

- `git archive SHA` → `WORK_DIR/source`, `WORK_DIR/wheel`, `WORK_DIR/engine-src`.
- `desktop_engine` ставится из `engine-src`, `TMPDIR` wheel-сьюта — на диск.
- apparmor/userns для нативных Electron/Tauri, `xvfb-run`, PostgreSQL — как в проверенной матрице v0.1.2.
- `--print-plan` — список сьютов и команд без запуска.
- Node для `REPO-05`: ищет `^22.22.2 || ^24.15.0 || >=26`; нет — явная причина до model eval.
- Пишет `WORK_DIR/matrix/state` (`START/END suite rc=`), итог — `MATRIX-FINAL rc=`.

**Тесты.** `bash -n`; `--print-plan`; полный прогон — P4 на финальном SHA.

## F7. `REPO-04`: network-namespace (безопасность)

**Что.** Проверка изоляции на уровне network namespace, а не только Python-сокета.

**Интерфейс.** `backend/scripts/code_action_scenario.py` дополняется полем `netns_inode` (`os.stat('/proc/self/ns/net').st_ino`); раннер запускает сценарий через `sudo unshare -n --` и сравнивает inode со своим.

**Приёмка.**

- `namespace=true` ⇔ inode сценария ≠ inode раннера; сетевое действие даёт `ENETUNREACH`.
- Недоступен `unshare -n` — в отчёте точная ошибка и `limitations=["network_scope=python-socket-denial"]` с условием повторной проверки.

**Тесты.** Мок-проверка сравнения inode; живой прогон — P3 (`K7`).

## F8. Браузерные артефактные проверки в CI

**Что.** `acceptance.yml` исполняет `tests/test_corpus_checks.py -m browser_artifacts` без пропуска.

**Почему.** В v0.1.2 факел/патруль/часы проверялись только на стенде (`V13-B04`).

**Как.** В job `core-and-wheels`: `pip install playwright`, `playwright install chromium` (с зависимостями), затем `pytest -m browser_artifacts`. Артефакты `rsvg` уже покрыты `librsvg2-bin` (v0.1.2).

**Приёмка.** `K8`: в логе acceptance — `browser_artifacts` тесты исполнены, skip 0.

## F9. Релизная дисциплина (процесс)

**Что.** Порядок выпуска, проверенный в v0.1.2: версии → гайд → апгрейд/откат → матрица → guards → зелёные workflow → тег → черновик → независимая проверка → evidence `[skip ci]`.

**Почему.** Позволяет проверять скачанный черновик, а не сборку.

**Чеклист.** В [ACCEPTANCE-EVIDENCE](ACCEPTANCE-EVIDENCE.md#проверка-draft-release); версии — девять файлов (pyproject, `__init__`, package.json, Cargo.toml, Cargo.lock, tauri.conf.json, appdata release, changelog, guide); тег — аннотированный; evidence — после тега.

**Приёмка.** `K9`.
