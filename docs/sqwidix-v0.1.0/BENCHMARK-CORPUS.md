# Sqwidix v0.1.0 — корпус реальных бенчмарков и сценариев

Принцип сохраняется: только канонические публичные промпты + реальные сценарии репозитория.

[Результаты прогонов на `amazon-kokoleka`](BENCHMARK-RESULTS.md).

## Блок A. Канонические публичные промпты (через `sqwidix run`)

| ID | Источник | Промпт | Критерии приёмки `v0.1.0` |
|---|---|---|---|
| `CAN-01-pelican-svg` | Simon Willison Pelican Benchmark | `"Generate an SVG of a pelican riding a bicycle"` (`pelican.svg`) | `exit_code=0`, `stop_reason="finish"`, валидный XML/SVG, рендер через `rsvg-convert` без ошибок (`0` `protocol_errors`, поиск/чтение SVG без сбоев) |
| `CAN-02-ogre-scene` | Визуально-кодовый эталон (`Ogre`) | `"Create a self-contained HTML file ogre.html with an interactive SVG or Canvas scene of an ogre guarding a stone bridge at dusk, including animated torchlight and a toggleable patrol mode."` | `exit_code=0`, `0` JS/console errors в headless Chromium, рабочий toggle patrol mode, PNG-скриншот |
| `CAN-03-clock-canvas` | Визуально-алгоритмический тест | `"Create analog_clock.html — a single-file analog clock using HTML5 Canvas with smooth second hand, hour numerals 1-12, and dark/light theme toggle."` | `exit_code=0`, `0` JS errors в Chromium, изменение canvas во времени, переключение темы |

## Блок B. Реальные сценарии репозитория

| ID | Файл | Задача для `v0.1.0` |
|---|---|---|
| `REPO-02-real-patch` | `checks/real_scenario_patch.py` | Сохранить `SCENARIO PASS` (`8/8`) на `tempfile` |
| `REPO-03-self-dev` | `checks/self_dev_scenario.py` | Сохранить `SCENARIO PASS` (`12/12`) |
| `REPO-04-code-action` | `backend/scripts/code_action_scenario.py` | Довести до `SCENARIO PASS` (`7/7`) за счёт безопасного `unshare` pre-probe fallback в `code_action.py` |
| `REPO-05-promptfoo-backlog` | `deploy/promptfoo/backlog-is-json.yaml` | Живой прогон на маршруте из `live_provider.py` с валидацией текста ответа по схеме v2 |
| `REPO-06-roles-eval-live` | `harness/tests/test_roles_eval_benchmark.py -m live_eval` | Обновить `LIVE_MODEL` и подтвердить `PASS` на `amazon-kokoleka` |

*(Устаревший `REPO-01` `checks/real_scenario.py` с удалённым `hermesrooms` архивируется в `V10-P0`/`V10-P2`.)*

## Блок C. Сравнение

1. `Sqwidix [model]` (`sqwidix run --json`)
2. `Sqwidix [model] + [model.mini]` (`spawn` + `BoundedSemaphore`)
3. `Hermes CLI` (`hermes chat -q ... -Q --yolo`)
4. `Gemini CLI` (при рабочем ключе/аккаунте)

В живом прогоне Promptfoo используется OpenAI-совместимый маршрут из `live_provider.py` вместо `echo`. Для моделей с отдельным полем рассуждения параметр `showThinking: false` оставляет в проверке только текст ответа.
