# Sqwidix v0.1.2 — результаты бенчмарков

**Статус плана на 10 декабря 2026 года.** База v0.1.1 зафиксирована, проверки артефактов вынесены в `checks/corpus.py`. Живой корпус v0.1.2, `REPO-02..06` и smoke выполнены на стенде; записи — в [журнале](#журнал-v012) ниже.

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

Маршрут по ролям: родитель и ребёнок — ZakAPI `opencode/deepseek-v4.1-flash-1017`, единственный источник значений — `harness/src/harness/live_provider.py`; ключ на стенде `~/.harness/keys/zakapi.key`, права `0600`, вне git. Флаги корпуса: `run --offline --non-interactive --mode ultra --wait-window 0 --json`; профиль: `timeout = 230`, `max_output_tokens = 16384`, `seconds = 240`, `steps = 8`, `checkpoint_every = 1`.

Явная проверка генерации перед живыми прогонами: `harness doctor` на стенде в 10:09:20 UTC — `model` (маршрут `/models` доступен), `model.id` (настроенный Model ID найден в каталоге) и `model.generation` («финальный текст получен (токены учтены)») — ok; ключ `0600`; локальный jev-эндпоинт в офлайн-корпусе не используется и помечен недоступным.

Все прогоны — 10.12.2026 UTC на стенде `amazon-kokoleka`. `unknown=1` — запрос, оставшийся без ответа и без подтверждённого расхода. Валидный артефакт при неуспешном CLI фиксируется как отдельный наблюдаемый результат.

| UTC, SHA, запуск | Сценарий, профиль, вариант | CLI-код / stop reason / секунды | Шаги / ошибки / токены / расход | Артефакт и итог проверки | Лог |
|---|---|---|---|---|---|
| 10:09, `a40e344`, попытка 1 | `CAN-01`, `[model]`, исходный | 0 / `finish` / 32 с | 7 шагов, 4 ошибки, 23 041 / 2 253, unknown=0 | SVG записан — ok | `p3.out/corpus/model-CAN-01-100937` |
| 10:10, `a40e344`, попытка 1 | `CAN-02`, `[model]`, исходный | 1 / `model_error`: `server_error`, HTTP 524 / 126 с | 0 шагов, 0 ошибок, 0 / 0, unknown=1 | артефакт отсутствует | `p3.out/corpus/model-CAN-02-101010` |
| 10:12, `a40e344`, попытка 1 | `CAN-03`, `[model]`, исходный | 1 / `steps` / 81 с | 9 шагов, 3 ошибки, 39 543 / 7 038, unknown=0 | HTML записан — ok: числа 1–12, движение, тема | `p3.out/corpus/model-CAN-03-101216` |
| 10:13, `a40e344`, попытка 1 | `CAN-01`, `[model] + [model.mini]`, исходный | 0 / `finish` / 54 с | 5 шагов, 2 ошибки, 21 778 / 4 431, unknown=0 | SVG записан — ok | `p3.out/corpus/model+mini-CAN-01-101337` |
| 10:14, `a40e344`, попытка 1 | `CAN-02`, `[model] + [model.mini]`, исходный | 1 / `model_error`: `server_error`, HTTP 524 / 126 с | 0 шагов, 0 ошибок, 0 / 0, unknown=1 | артефакт отсутствует | `p3.out/corpus/model+mini-CAN-02-101431` |
| 10:16, `a40e344`, попытка 1 | `CAN-03`, `[model] + [model.mini]`, исходный | 1 / `steps` / 124 с | 9 шагов, 4 ошибки, 33 585 / 12 940, unknown=0 | HTML записан, проверка `movement_static`: `frame_changes=0`, JS-ошибка `hand is not a function` — дефект артефакта | `p3.out/corpus/model+mini-CAN-03-101637` |
| 10:29, `668cbba`, попытка 2 | `CAN-01`, `[model]`, исходный | 1 / `steps` / 164 с | 9 шагов, 3 ошибки, 35 003 / 16 936, unknown=0 | SVG записан — ok | `p3.out/corpus2/model-CAN-01-102900` |
| 10:31, `668cbba`, попытка 2 | `CAN-02`, `[model]`, исходный | 0 / `finish` / 182 с | 8 шагов, 4 ошибки, 38 040 / 18 956, unknown=0 | ogre.html — факел, патруль, стоп — ok | `p3.out/corpus2/model-CAN-02-103145` |
| 10:34, `668cbba`, попытка 2 | `CAN-03`, `[model]`, исходный | 1 / `steps` / 88 с | 9 шагов, 4 ошибки, 38 832 / 8 784, unknown=0 | analog_clock.html — ok | `p3.out/corpus2/model-CAN-03-103456` |
| 10:36, `668cbba`, попытка 2 | `CAN-01`, `[model] + [model.mini]`, исходный | 0 / `finish` / 153 с | 6 шагов, 2 ошибки, 17 564 / 15 334, unknown=0 | SVG записан — ok | `p3.out/corpus2/model+mini-CAN-01-103628` |
| 10:39, `668cbba`, попытка 2 | `CAN-02`, `[model] + [model.mini]`, исходный | 1 / `model_error`: `server_error`, HTTP 524 / 125 с | 0 шагов, 0 ошибок, 0 / 0, unknown=1 | артефакт отсутствует | `p3.out/corpus2/model+mini-CAN-02-103901` |
| 10:41, `668cbba`, попытка 2 | `CAN-03`, `[model] + [model.mini]`, исходный | 0 / `finish` / 127 с | 8 шагов, 2 ошибки, 26 892 / 13 935, unknown=0 | analog_clock.html — ok | `p3.out/corpus2/model+mini-CAN-03-104107` |
| 10:47, `668cbba` | `REPO-02`, офлайн | 0 / сценарий / — | steps=8 | патч применён, файл на диске сверен | `p3.out/repo-668cbba.log`, `evidence/l8-patch-scenario.json` |
| 10:47, `668cbba` | `REPO-03`, офлайн | 0 / сценарий / — | 12/12 проверок, 2 раунда, bounded=7, guard=yes | сценарий саморазвития пройден | `p3.out/repo-668cbba.log`, `evidence/h-self-dev-scenario.json` |
| 10:47, `668cbba` | `REPO-04`, офлайн | 0 / сценарий / — | steps=5, 7/7 проверок | карта 1001 файлов, символ найден, контекст ограничен, правка на диске; изоляция — ниже | `p3.out/repo-668cbba.log`, `p3.out/repo04-668cbba.json` |
| 10:49, `668cbba` | `REPO-05`, живой Promptfoo | 0 / 1/1 passed / 36 с | 3 559 токенов: 171 промпт, 3 388 completion (2 443 reasoning) | JSON прошёл компактный контракт и полную схему backlog v2 | `p3.out/repo05.json`, `p3.out/repo-live.log` |
| 10:49, `668cbba` | `REPO-06`, живой role eval | 0 / `1 passed, 2 deselected` / 19,45 с | маршрут из `live_provider`, статус 0 | критерии штатные, путь workspace-relative | `p3.out/repo-live.log` |
| 10:49, `668cbba` | `SMOKE-MINI`, `[model] + [model.mini]`, живой | 0 / `finish` / 12 с | 3 шага, 0 ошибок, 10 439 / 438, unknown=0 | 1 дочерний агент, 1 чтение фикстуры ребёнком, цитата в финальном summary | `p3.out/smoke/smoke-104928` |

### Диагностические повторы

| UTC, SHA | Сценарий | Исход | Причина повтора |
|---|---|---|---|
| 10:51, `668cbba` | `REPO-05` (повтор прогона) | 0, 1/1 passed, Node.js 24.22.3 | первая попытка в 10:49 остановилась на engines-проверке promptfoo 0.127.0 под системным Node.js 22.22.1 (`^22.22.2 || ^24.15.0 || >=26`) до обращения к модели — расхода нет; то же окружение, что в v0.1.1 |
| 10:45, `668cbba` | `CAN-02`, `[model] + [model.mini]`, исходный | 1 / `model_error`: `server_error`, HTTP 524 / 125 с, unknown=1 | внешний сбой провайдера подтверждён классификацией `server_error` в 10:39; один повтор после восстановления провайдера (соседние прогоны 10:41–10:43 прошли) — повтор тоже остановился внешней ошибкой 524 |

Санкционированный лимит диагностических повторов корпуса исчерпан: `CAN-02` в профиле mini завершился внешним `HTTP 524` во всех трёх попытках (10:10, 10:39 на `a40e344`/`668cbba` и повтор 10:45). Гейт остаётся открытым; условие закрытия — повтор исходного варианта при стабильном провайдере, отдельного решения о новом повторе не требуется, но расход должен вписаться в согласованный бюджет. Успешный повтор не заменил бы исходные записи.

### Наблюдаемые причины остановок

- Внешние сбои провайдера: `HTTP 524` (`server_error`, `usage_uncertain`) — четыре попытки `CAN-02` (все три mini и одна model). Тот же сценарий в профиле model прошёл в 10:31, соседние прогоны в 10:41–10:43 прошли, то есть сбой привязан к моменту запроса, а не к промпту.
- Ошибки протокола модели: DSML-нативные вызовы (`<｜DSML｜ calls>` с `search_files`, `write`, `read`), JSON с неэкранированными переносами строк внутри строки `content` и плоский `write` без `params`. Каждая коррекция — штатный шаг в общих лимитах; при 3–4 ошибках бюджет `steps = 8` исчерпывается на самопроверке. В этих случаях артефакт был записан и прошёл проверку (валидный артефакт при неуспешном CLI — отдельный наблюдаемый результат). Исключение — первая попытка mini `CAN-03`: дефект самого артефакта (`hand is not a function`, стрелка неподвижна).
- Проверка артефактов первой попытки сначала вернула `browser_unavailable` (в раннере не был экспортирован `BROWSER_PYTHON`); повторная офлайн-проверка тех же каталогов дала финальные исходы (model `CAN-03` — ok, mini `CAN-03` — `movement_static`), исходные файлы отчётов сохранены рядом (`result-recheck.json`).
- Версия кода каждой попытки подтверждена не только штампом `run.json`, но и содержимым checkpoint: все шесть случаев первой попытки содержат системный формат до DSML-правки (`a40e344`), все случаи второй — с DSML-запретом (`668cbba`).

### Сравнительный охват

Hermes — исторические результаты v0.1.1 (данные 08.12.2026, маршрут `https://api.minimax.chat/v1`, модель MiniMax-M4): `CAN-01` — валидный XML и PNG 800×640; `CAN-02` — остановка по таймауту CLI; `CAN-03` — HTTP 429 (`2056`) за 15,80 с. Второй исторический маршрут `deepseek-bridge/deepseek-v4.1-flash:free` вернул HTTP 429 во всех трёх сценариях. Условия маршрутов отличаются от прогона Sqwidix, сравнение скорости между CLI не приводится.

Gemini — живой прогон исключён решением владельца, зафиксированным для v0.1.1 (preflight Gemini CLI 0.72.1 вернул код 41 с запросом авторизации). Для v0.1.2 сохранён тот же сравнительный охват; новый живой прогон Gemini требует отдельного решения и доступа.

### Ревью P3: первый старт, протокол, разрешения, бюджет, отмена, Desktop, совместимость

- Первый старт: default-профиль локальный и без ключа (`harness/tests/test_live_provider_source.py::test_default_profile_is_local_and_keyless`); `harness doctor` на стенде — границы workspace, ключ `0600`, маршрут, Model ID, генерация.
- Протокол: один финальный JSON `action/params`, плоский `finish` только для завершения, типизированные коды ошибок, короткая коррекция штатным шагом, запрет DSML и нативных вызовов, исполнение только из финального ответа — `harness/tests/test_loop.py`; живой корпус выше показывает коррекции в реальном цикле без подсказки оператора.
- Разрешения: действие вне роли — наблюдение без JEJ и без сайд-эффекта (`test_action_not_allowed_to_role_is_observation_and_skips_jev`), правила согласований сохранены — остановка до действия и `permission_required` (`tests/test_recovery_p2.py`).
- Бюджет и лимиты: секунды, шаги, ошибки протокола и бюджет общие, коррекция считается шагом — подтверждено живыми остановками `steps` с записанным и валидным артефактом.
- Отмена: `CancelToken`, отмена ожидания детей с корректным статусом слота, CLI-отмена; неизвестный исход остановленного действия — `stop.deferred` и баннер с причиной.
- Desktop: нативные прогоны фазы P2 (Electron 3/3 и полный Tauri) выполнены на стенде с кодом фазы P2; коммиты P3 (`8de4bf4`, `668cbba`) меняют только текст формата ответа, манифест корпуса и тесты и не затрагивают транспорт sidecar; контрольный прогон нативных оболочек на релизном SHA входит в стендовую матрицу P4.
- Совместимость: checkpoint реальной сессии v0.1.1 возобновляется текущим кодом (fixture `v011_session/`), старые профили парсятся, IPC Desktop не менялся.

Под таблицей записаны Model ID по ролям, флаги и лимиты, наблюдаемые сбои провайдера, причины повторов и ссылки на вывод валидаторов. Для пропуска указана причина и условие повторной проверки.

## Матрица, обновление и релиз v0.1.2

### Обновление с v0.1.1 и откат (10.12.2026, стенд)

Рецепт повторён с v0.1.1: loopback-фикстура, приватный профиль с ключом `0600` вне git, детерминированное прерывание через 404.

- Апгрейд 0.1.1 → 0.1.2 (13:29 UTC): baseline wheel 0.1.1, профиль и ключ созданы, сессия прервана `model_error` с незавершённым checkpoint; установлен 0.1.2; `--version` = 0.1.2, `doctor` подтвердил каталог и Model ID, `sessions list/show` видят сессию, `sessions resume` завершил checkpoint, созданный 0.1.1; исходный артефакт не изменился (mtime и содержимое), config и ключ байт-в-байт, права `0600`. Exit 0.
- Откат на копии данных: сессия, созданная 0.1.2, прервана так же; `cp -a` каталогов состояния в копию с переписанным config на пути копии; принудительная установка 0.1.1 (`--force-reinstall`); `--version` = 0.1.1, `doctor`, `sessions list/show`, `sessions resume` завершил checkpoint, записанный 0.1.2; артефакты копии не изменились (mtime и содержимое). Exit 0.
- Лог: `~/sqwidix-v012/upgrade/upgrade.log`.

### Стендовая матрица (10.12.2026)

Первая попытка на `8a4c7ce` (13:31–13:37 UTC): 8 из 10 сьютов rc=0 (server deps, desktop_engine, pg roundtrip, backend, frontend с 71 Chromium, rust, tauri, electron 3/3). rc=1 у `core` и `wheel` — обе причины окружения стенда, не кода:

- `core`: тест единственного определения live-маршрута нашёл копию модуля в `harness/build/`, оставленную параллельной установкой `desktop_engine` в дерево исходников (то же ложное срабатывание зафиксировано в матрице v0.1.1). Дополнительно один флейк `test_heartbeat_transport_failure_stops_as_lost` под нагрузкой: первый beat (0.02 с) мог обогнать вход чата в блокировку. Исправлено детерминированно (`fail_beat` молчит до `entered`) в `dad4c64`; 42 прогона подряд зелёные.
- `wheel`: `Errno 28` — tmpfs `/tmp` заполнен на 99 %, а скрипт собирает три wheels и три venv в `mktemp`-каталоге. Для повторной матрицы `TMPDIR` wheel-сьюта перенаправлен на диск `/`.

Итоговая матрица на `dad4c64` (13:45–13:50 UTC, чистые snapshot: `source` и `wheel` из `git archive`, `desktop_engine` ставится из отдельной копии `engine-src`, чтобы не загрязнять дерево исходников): **все 10 сьютов rc=0** — `core` (2478 passed, 1 skipped — браузерная фикстура без Playwright в этом venv; self-install и Rust profile supervisor — 36), установленный wheel (5), server deps, backend (745), pg roundtrip, frontend (typecheck, 422 Vitest, 71 Chromium), desktop_engine, rust (cargo check/test/build), нативный Tauri (полный сценарий, включая HTTP 401/503/429, fallback и lifecycle детей) и Electron 3/3. Лог: `~/sqwidix-v012/release-matrix/matrix/state`.

Четыре локальных guard на `dad4c64`: `check-docs`, `secret_scan.py` (178 подтверждённых, 4459 файлов), `rename_guard.py`, `gen_secret_paths.py --check` и `git diff --check` — чисто.

### CI на финальном SHA

| Прогон | SHA | Результат |
|---|---|---|
| `acceptance.yml` | `8a4c7ce` | fail: 3 теста корпуса SVG — `rsvg_unavailable` (ubuntu-24.04 без `rsvg-convert`) |
| `nightly.yml` | `8a4c7ce` | success: live-job 21,19 с, `status=0` |
| `acceptance.yml` | `42baf35` | success после установки `librsvg2-bin` |
| `nightly.yml` | `42baf35` | success |
| `acceptance.yml` | `dad4c64` | success, 5/5 job: [run 48559259022](https://github.com/drakezakuru/harness/actions/runs/48559259022) |
| `nightly.yml` | `dad4c64` | success, реальный live-job: [run 48559258998](https://github.com/drakezakuru/harness/actions/runs/48559258998) |
| `release-desktop.yml` | тег `v0.1.2` | success: [run 48560738308](https://github.com/drakezakuru/harness/actions/runs/48560738308) — build-linux x64/arm64, sign, publish-release; черновик: 18 вложений, `14/14 OK`, `cosign verify-blob: Verified OK` (identity `refs/tags/v0.1.2`), версии и архитектуры сверены |

Аннотированный тег `v0.1.2` (`668951b` → `dad4c64`) поставлен и запушен 10.12.2026; черновик скачан и независимо проверен в 14:11 UTC — записи в [приёмке](ACCEPTANCE-EVIDENCE.md#проверка-draft-release-v012). Публикация черновика остаётся за отдельным подтверждением владельца.
