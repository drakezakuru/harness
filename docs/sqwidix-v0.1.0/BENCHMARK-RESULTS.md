# Sqwidix v0.1.0 — результаты бенчмарков

Прогоны выполнены 8 декабря 2026 года на `amazon-kokoleka` по [корпусу v0.1.0](BENCHMARK-CORPUS.md). Канонические задачи запускались в отдельных временных каталогах. Время включает запуск CLI и обращение к провайдеру.

## Канонические задачи

| Задача | Sqwidix `[model]` | Hermes CLI | Проверка артефакта |
|---|---|---|---|
| `CAN-01` — `pelican.svg` | HTTP 429, `model_error`, код 1, 0,77 с | HTTP 429, код 1, 15,09 с | SVG отсутствует |
| `CAN-02` — `ogre.html` | HTTP 429, `model_error`, код 1, 0,67 с | HTTP 429, код 1, 15,49 с | HTML отсутствует |
| `CAN-03` — `analog_clock.html` | HTTP 429, `model_error`, код 1, 0,77 с | HTTP 429, код 1, 20,68 с | HTML отсутствует |

Оба CLI обращались к одному маршруту `deepseek-bridge/deepseek-v4.1-flash:free`. Измеренное время отражает обработку отказа провайдера. Критерии SVG и Chromium остаются открытыми до получения файлов.

Sqwidix с `[model]` и `[model.mini]` завершился с `model_error`, кодом 1 и HTTP 429 за 0,82 с, до создания субагента. Потолок конкурентности подтверждён отдельными тестами дочерних задач.

Gemini CLI `0.72.1` завершил проверочный headless-запрос кодом 41 с требованием авторизации. Канонические задачи Gemini ожидают рабочего ключа или аккаунта.

## Сценарии репозитория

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
