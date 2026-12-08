# Sqwidix v0.1.0 — результаты бенчмарков

Прогоны выполнены 8 декабря 2026 года на `amazon-kokoleka` по [корпусу v0.1.0](BENCHMARK-CORPUS.md). Канонические задачи запускались в отдельных временных каталогах. Время включает запуск CLI и обращение к провайдеру.

## Повтор на маршруте ZakAPI (08.12.2026)

На маршруте `https://api.zakapi.tech/v1`, Model ID `opencode/deepseek-v4.1-flash-1017`, preflight генерации ответил HTTP 200. `scripts/run-live-acceptance.sh` на стенде (checkout `ca65e37`, venv v0.1.0) вернул `1 passed, 2 deselected in 35.18s`, `status=0` в 16:52 UTC. `REPO-06` прошёл на обоих фикстурах (`known_bug` и `clean_repo`). Ключ хранится в `/home/ubuntu/.harness/keys/zakapi.key` (`0600`).

Повтор `nightly.yml` на `v0.1.0-work` (`8f1f069`) прошёл в 16:56 UTC: `1 passed, 2 deselected in 16.30s`, `status=0`. [GitHub Actions](https://github.com/drakezakuru/harness/actions/runs/48111932712)

## MiniMax-M4

На `https://api.minimax.chat/v1` каталог вернул HTTP 200 с ID `MiniMax-M4`, а первый прямой запрос генерации вернул HTTP 200. В последующих прогонах провайдер вернул HTTP 429 с кодом `2056` и сообщением об исчерпании лимита Token Plan. На 13:16 UTC остаток текущего окна `general` составлял 0%, недельный остаток — 28%. API указал сброс окна 8 декабря в 16:00 UTC.

| Задача | Sqwidix, исходный промпт | Sqwidix, уточнение для headless | Hermes CLI, уточнение для headless |
|---|---|---|---|
| `CAN-01` | Уточняющий вопрос, частичное завершение, код 1, 43,26 с. SVG отсутствует. | Ошибки протокола, затем HTTP 429, код 1, 197,91 с. SVG отсутствует. | `pelican.svg` создан, XML валиден, `rsvg-convert` создал PNG 800×640. CLI превысил лимит 280 с. |
| `CAN-02` | `model_error`, код 1, 96,54 с. HTML отсутствует. | HTTP 429, код 1, 120,48 с. HTML отсутствует. | CLI не завершился в отведённое время. HTML отсутствует. |
| `CAN-03` | Уточняющий вопрос, частичное завершение, код 1, 43,66 с. HTML отсутствует. | HTTP 429, код 1, 17,45 с. HTML отсутствует. | HTTP 429 (`2056`), код 1, 15,80 с. HTML отсутствует. |

В повторе для headless исходные промпты дополнены именем артефакта и указанием продолжать без уточнений. Полная приёмка `CAN-01..03` открыта. Chromium-проверки `CAN-02..03` ожидают HTML.

- **`[model] + [model.mini]` PASS.** Обе роли использовали `MiniMax-M4`. Родитель запустил `reviewer`, тот прочитал `note.txt` и завершился. Родитель дождался результата и вернул ожидаемое `octopus`. Код 0, 17,41 с.
- **`REPO-05` PASS.** Promptfoo `0.127.0` проверил живой ответ по схеме backlog v2, 1 прошёл, 0 ошибок, 35 с. Прогон использовал конкретный сценарий экспорта и `showThinking: false`. Серверный лог `promptfoo/run-v2.log`.
- **`REPO-06` PASS на стенде.** `scripts/run-live-acceptance.sh` на `amazon-kokoleka` вернул `1 passed, 2 deselected in 27.78s`. Серверный лог `repo06-v2.log`. Повтор в CI завершился `model_error` в период исчерпания квоты. [GitHub Actions](https://github.com/drakezakuru/harness/actions/runs/48067481336)

## Предыдущий маршрут Zakapi

### Канонические задачи

| Задача | Sqwidix `[model]` | Hermes CLI | Проверка артефакта |
|---|---|---|---|
| `CAN-01` — `pelican.svg` | HTTP 429, `model_error`, код 1, 0,77 с | HTTP 429, код 1, 15,09 с | SVG отсутствует |
| `CAN-02` — `ogre.html` | HTTP 429, `model_error`, код 1, 0,67 с | HTTP 429, код 1, 15,49 с | HTML отсутствует |
| `CAN-03` — `analog_clock.html` | HTTP 429, `model_error`, код 1, 0,77 с | HTTP 429, код 1, 20,68 с | HTML отсутствует |

Оба CLI обращались к одному маршруту `deepseek-bridge/deepseek-v4.1-flash:free`. Измеренное время отражает обработку отказа провайдера. Критерии SVG и Chromium остаются открытыми до получения файлов.

Sqwidix с `[model]` и `[model.mini]` завершился с `model_error`, кодом 1 и HTTP 429 за 0,82 с, до создания субагента. Потолок конкурентности подтверждён отдельными тестами дочерних задач.

Gemini CLI `0.72.1` завершил проверочный headless-запрос кодом 41 с требованием авторизации. Канонические задачи Gemini ожидают рабочего ключа или аккаунта.

### Сценарии репозитория

| Задача | Результат | Доказательство |
|---|---|---|
| `REPO-02` — реальный патч | **PASS 8/8** | `SCENARIO PASS steps=8`, `evidence/l8-patch-scenario.json` |
| `REPO-03` — self-dev | **PASS 12/12** | `SCENARIO PASS checks=12/12 rounds=2 bounded=7 guard=yes`, `evidence/h-self-dev-scenario.json` |
| `REPO-04` — code action | **PASS 7/7** | `SCENARIO PASS steps=5 checks=7`, `p3-repo04.json` |
| `REPO-05` — Promptfoo `0.127.0`, схема v2 | **FAIL** | Маршрут корпуса вернул HTTP 404. Маршрут из каталога вернул HTTP 429, после чего исчерпан лимит времени прогона. Ответа для проверки схемы нет. `promptfoo.ugepcuE6` |
| `REPO-06` — live role eval | **FAIL** | `known_bug` остановился с `model_error`. Каталог ответил на запрос с ключом, а запрос завершения напрямую вернул HTTP 429. В pytest один тест завершился ошибкой. [GitHub Actions](https://github.com/drakezakuru/harness/actions/runs/48059072478) |

Исходный маршрут корпуса `free/deepseek-v4.1-flash:free` вернул HTTP 404. Новый ID присутствовал в `/models`. Он и два других маршрута каталога вернули HTTP 429 на `/chat/completions`.

С другим предоставленным ключом `GET /models` вернул HTTP 200. Все три ID из каталога (`deepseek-bridge/deepseek-v4.1-flash:free`, `deepseek-bridge/deepseek-v4.1-flash`, `sbase/deepseek-flash`) вернули HTTP 429 с ошибкой квоты и `Retry-After: 5` на `POST /chat/completions`. Повторный `REPO-06` с паузами 5 и 15 секунд трижды завершился `model_error` на тесте `known_bug`.

Сырые логи и артефакты прогонов находятся в закрытом каталоге `~/sqwidix-v010` на `amazon-kokoleka`.
