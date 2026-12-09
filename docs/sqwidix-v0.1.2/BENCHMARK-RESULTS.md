# Sqwidix v0.1.2 — результаты бенчмарков

**Статус плана на 9 декабря 2026 года.** База v0.1.1 зафиксирована, проверки артефактов вынесены в `checks/corpus.py`. Живые прогоны v0.1.2 ещё не начаты.

## Зафиксированные входы v0.1.1

Маршрут основной и mini-модели: ZakAPI `https://api.zakapi.tech/v1`, Model ID `opencode/deepseek-v4.1-flash-1017`. Ключ хранится вне git с правами `0600`. Профили: `[model]` без mini и `[model] + [model.mini]` на том же маршруте.

Команда исходного варианта (без ручной подсказки о JSON):

```bash
sqwidix run --offline --non-interactive --mode ultra --wait-window 0 \
  --config CASE/profile.toml --json "<канонический текст>"
```

Лимиты исходного варианта: `seconds = 240`, `steps = 8`, `checkpoint_every = 1`. Исторический headless-вариант добавлял `--role coder` и дописывал к промпту указание писать артефакт первым действием; он сохранён отдельной строкой и не является входом v0.1.2. Повторы с явным форматом ответа (`headless-format`) использовали `seconds = 180`, `steps = 6` и отдельный текст с ручной инструкцией о JSON.

Канонические тексты закреплены машинно в [`checks/corpus/can-corpus.json`](../../checks/corpus/can-corpus.json):

| ID | Файл | Текст |
|---|---|---|
| `CAN-01` | `pelican.svg` | `Generate an SVG of a pelican riding a bicycle` |
| `CAN-02` | `ogre.html` | `Create a self-contained HTML file ogre.html with an interactive SVG or Canvas scene of an ogre guarding a stone bridge at dusk, including animated torchlight and a toggleable patrol mode.` |
| `CAN-03` | `analog_clock.html` | `Create analog_clock.html — a single-file analog clock using HTML5 Canvas with smooth second hand, hour numerals 1-12, and dark/light theme toggle.` |

## База v0.1.1

| Проверка | Записанный результат |
|---|---|
| `CAN-01` | Исходные варианты упёрлись в лимит времени. Последние headless-варианты прошли за 51 с и 24 с с нулём ошибок протокола. |
| `CAN-02` | Исходные варианты упёрлись в лимит времени. Headless-повторы прошли за 109 с и 27 с. У основного профиля был один исправленный пустой финал. Факел и патруль проверены Chromium. |
| `CAN-03` | Исходные варианты упёрлись в лимит времени или шагов. Headless-прогоны обоих профилей прошли за 34 с и 52 с, ошибок протокола 0. |
| `REPO-02..06` | Пройдено, включая живой Promptfoo и role eval. `REPO-04` зафиксировал ограничение сетевой изоляции стенда. |
| `SMOKE-MINI` | Живое делегирование прошло за 16 с с нулём ошибок протокола. |
| Live-job тега v0.1.1 | `1 passed, 2 deselected in 18.05s`. [GitHub Actions](https://github.com/drakezakuru/harness/actions/runs/48341617930/job/148437324395) |

[Первичные записи v0.1.1](../sqwidix-v0.1.1/BENCHMARK-RESULTS.md)

### Исходный вариант и исторические повторы

Все строки — 09.12.2026 UTC на стенде `amazon-kokoleka`. Расход приведён как вход/выход токенов; `unknown=1` означает запрос, оставшийся без ответа по дедлайну и без подтверждённого расхода. Проверка артефакта отделена от кода CLI.

| Вариант | Профиль, сценарий | CLI | Stop reason | Артефакт | Шаги, токены, unknown |
|---|---|---|---:|---|---|
| Исходный | `[model]`, CAN-01 | 1 | `seconds_exhausted`, 241 с, 4 ошибки протокола | нет | 4, 7 966 / 32 768, unknown=1 |
| Исходный | `[model]`, CAN-02 | 1 | `seconds_exhausted`, 241 с, 3 ошибки | нет | 3, 5 928 / 24 576, unknown=1 |
| Исходный | `[model]`, CAN-03 | 1 | `seconds_exhausted`, 240 с, 4 ошибки | нет | 5, 10 156 / 24 772, unknown=1 |
| Исходный | `[model] + [model.mini]`, CAN-01 | 1 | `seconds_exhausted`, 241 с, 4 ошибки | нет | 4, 8 075 / 22 946, unknown=1 |
| Исходный | `[model] + [model.mini]`, CAN-02 | 1 | `seconds_exhausted`, 241 с, 3 ошибки | нет | 3, 6 010 / 16 409, unknown=1 |
| Исходный | `[model] + [model.mini]`, CAN-03 | 1 | `steps`, 46 с, 5 ошибок | нет | 9, 40 567 / 4 353, unknown=0 |
| Headless без ручной подсказки | `[model]`, CAN-01 | 0 | `finish`, 57 с, 1 ошибка | SVG/XML, PNG 400×300 | 5, 15 471 / 7 860, unknown=0 |
| Headless без ручной подсказки | `[model]`, CAN-02 | 1 | `seconds_exhausted`, 241 с, 3 ошибки | нет | 3, 5 802 / 24 576, unknown=1 |
| Headless без ручной подсказки | `[model]`, CAN-03 | 0 | `finish`, 34 с, 0 ошибок | 12 чисел, движение, тема | 2, 5 693 / 4 313, unknown=0 |
| Headless без ручной подсказки | `[model] + [model.mini]`, CAN-01 | 0 | `finish`, 136 с, 1 ошибка | SVG/XML, PNG 400×300 | 5, 14 271 / 14 897, unknown=0 |
| Headless без ручной подсказки | `[model] + [model.mini]`, CAN-02 | 1 | `seconds_exhausted`, 240 с, 2 ошибки | нет | 2, 3 781 / 16 384, unknown=1 |
| Headless без ручной подсказки | `[model] + [model.mini]`, CAN-03 | 0 | `finish`, 52 с, 0 ошибок | 12 чисел, движение, тема | 2, 5 580 / 7 159, unknown=0 |
| Headless-format, ручная подсказка | `[model]`, CAN-01 | 0 | `finish`, 51 с, 0 ошибок | SVG/XML, PNG 400×300 | 4, 11 648 / 4 195, unknown=0 |
| Headless-format, ручная подсказка | `[model]`, CAN-02 | 0 | `finish`, 109 с, 1 `empty_final_content` | Chromium: факел, патруль, стоп | 3, 7 782 / 10 366, unknown=0 |
| Headless-format, ручная подсказка | `[model] + [model.mini]`, CAN-01 | 0 | `finish`, 24 с, 0 ошибок | SVG/XML, PNG 400×300 | 4, 10 901 / 1 370, unknown=0 |
| Headless-format, ручная подсказка | `[model] + [model.mini]`, CAN-02 | 0 | `finish`, 27 с, 0 ошибок | Chromium: факел, патруль, стоп | 2, 5 912 / 2 502, unknown=0 |

Наблюдаемая причина исходных остановок: каждый шаг упирался в `max_tokens = 8192`, ответ обрывался на середине JSON, а пустой финал давал `empty_final_content`. Поэтому исходный вход не доходил до записи. Это подтверждает `V12-B01`/`V12-B02`; исправление проверяется в `V12-P1`.

## Проверки артефактов P0

Повторяемая команда и фикстуры:

```bash
python3 -I -B checks/corpus.py selftest --browser
```

| Проверка | Положительная фикстура | Дефектная фикстура | Ожидаемый отказ |
|---|---|---|---|
| SVG | `checks/fixtures/corpus/pelican-valid.svg` | `pelican-invalid.svg` | `xml_error` |
| SVG, корень | `pelican-valid.svg` | `pelican-wrong-root.svg` | `wrong_root` |
| Факел | `ogre-valid.html`, `ogre-canvas-valid.html` | `ogre-no-torch.html` | `torch_static` |
| Патруль | `ogre-valid.html`, `ogre-canvas-valid.html` | `ogre-no-patrol.html`, `ogre-canvas-no-patrol.html` | `patrol_static` |
| Часы, движение | `clock-valid.html` | `clock-static.html` | `movement_static` |
| Часы, числа | `clock-valid.html` | `clock-no-numerals.html` | `numerals_missing` |

09.12.2026, стенд `amazon-kokoleka`, `~/sqwidix-v012/p0.fixtures`, Chromium 1255 через Playwright 1.65.3, `rsvg-convert 2.61.3`: `selftest --browser` три раза подряд дал 11/11 ожидаемых исходов. Локально `pytest tests/test_corpus_checks.py -q` — `5 passed, 1 skipped` (браузерная фикстура пропущена без optional extra). Строки `run.json` для отчёта содержат SHA, версию, сценарий, профиль, вариант, флаги, лимиты и хэш промпта; секреты вырезаются при сборе.

Проверка на сохранённых артефактах v0.1.1 (тот же стенд, `report --case`): все шесть успешных headless-артефактов дали `cli_exit=0`, `finish`, `artifact_check=ok` — `root-CAN-01-headless`, `mini-CAN-01-headless`, `root-CAN-02-headless-format`, `mini-CAN-02-headless-format`, `root-CAN-03-headless`, `mini-CAN-03-headless`. Исходный `root-CAN-01-canonical` дал `exit 1`, `seconds_exhausted`, 4 ошибки протокола и `missing_artifact` — валидного файла при остановке CLI нет. Проверка отличает этот случай от полного успеха.

## Диагностические прогоны V12-P1

Прогоны выполнены 09.12.2026 UTC на стенде `amazon-kokoleka` из рабочего дерева фазы P1 (до коммита фазы), поэтому это диагностика, а не релизный зачёт; финальный корпус выполняется на кандидате в `V12-P3`. Профиль: `[model]` (без mini), `timeout = 230`, `max_output_tokens = 16384`, лимиты `seconds = 240`, `steps = 8`, `--offline --non-interactive --mode ultra --wait-window 0`, промпт — исходный канонический текст без каких-либо дополнений оператора.

| UTC | Сценарий | CLI | Stop reason | Коррекции движка | Артефакт | Шаги, токены |
|---|---|---|---|---|---|---|
| 21:55 | CAN-01 | 0 | `finish`, 147 с | 2: `invalid_json`, `invalid_schema` | SVG 3 057 Б, XML/PNG 800×600 — ok | 7, 25 337 / 19 405 |
| 22:02 | CAN-02, первая попытка | 1 | `model_error: timeout`, 121 с | 0 (запрос превысил `timeout = 120`) | нет | 0, 0 / 0, unknown=1 |
| 22:10 | CAN-02, повтор с `timeout = 230` | 0 | `finish`, 117 с | 2: `invalid_schema` ×2 | ogre.html 6 551 Б — факел, патруль, стоп — ok | 7, 28 423 / 20 457 |
| 22:19 | CAN-03 | 0 | `finish`, 112 с | 4: `invalid_json` ×4 | analog_clock.html 3 126 Б — числа, движение, тема — ok | 8, 24 802 / 15 836 |

Наблюдения. Все коррекции прошли штатным циклом: каждая увеличивала счётчик шагов и ошибок протокола, повторные ответы не исполнялись из рассуждений, побочные эффекты появились только у принятых действий. Первая попытка CAN-02 остановилась по таймауту одного запроса при стандартном `timeout = 120`; после повышения таймаута в профиле прогона исходный промпт прошёл. Каталоги прогонов на стенде: `~/sqwidix-v012/p1-live.can01`, `p1-live.can02`, `p1-live.can02b` (таймаут), `p1-live.can02c`, `p1-live.can03`.

## Журнал v0.1.2

| UTC, SHA, запуск | Сценарий, профиль, вариант | CLI-код / stop reason / секунды | Запросы / ошибки / токены / расход | Артефакт и итог проверки | Лог |
|---|---|---|---|---|---|
| Ожидается | CAN-01, CAN-02, CAN-03 по одному ряду на каждый профиль и попытку | — | — | — | — |
| Ожидается | REPO-02..06 и SMOKE-MINI по одному ряду на каждый прогон | — | — | — | — |

Под таблицей записывать Model ID по ролям, флаги и лимиты, наблюдаемые сбои провайдера, причины повторов и ссылки на вывод валидаторов. Для пропуска указывать причину и условие повторной проверки. Валидный артефакт при неуспешном CLI фиксируется как отдельный наблюдаемый результат.
