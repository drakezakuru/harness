# Sqwidix v0.0.9 — корпус реальных бенчмарков и сценариев

Принцип: **никаких выдуманных игрушечных промптов**. Используются только:
1. Канонические публичные промпты из индустриальных LLM-бенчмарков;
2. Реальные сценарии самого репозитория (`checks/*.py`, `backend/scripts/code_action_scenario.py`);
3. Методика замера из [ОЦЕНКА-СУБАГЕНТОВ.md](../review/ОЦЕНКА-СУБАГЕНТОВ.md).

## Блок A. Канонические публичные промпты (через `sqwidix run` / `sqwidix chat`)

| ID | Источник / тип | Точный промпт | Что проверяется (автоматически + визуально) |
|---|---|---|---|
| `CAN-01-pelican-svg` | Simon Willison Pelican Benchmark | `"Generate an SVG of a pelican riding a bicycle"` (сохранить в `pelican.svg` в рабочей папке) | Валидный XML/SVG (`xml.etree.ElementTree`), непустые `<svg>`, `<path>`/`<circle>`/`<polygon>`, наличие ключевых элементов (колёса, рама, руль, клюв/крылья), рендер в PNG (headless Chromium / `rsvg-convert`) без ошибок |
| `CAN-02-ogre-scene` | Канонический визуально-кодовый промпт (`Ogre`) | `"Create a self-contained HTML file ogre.html with an interactive SVG or Canvas scene of an ogre guarding a stone bridge at dusk, including animated torchlight and a toggleable patrol mode."` | Валидный standalone HTML без внешних CDN, `0` JS console errors в headless Chromium, наличие `<svg>`/`<canvas>`, интерактивный переключатель режима патрулирования, рендер скриншота |
| `CAN-03-clock-canvas` | Визуально-алгоритмический тест | `"Create analog_clock.html — a single-file analog clock using HTML5 Canvas with smooth second hand, hour numerals 1-12, and dark/light theme toggle."` | Проверка в Playwright/Chromium: отсутствие JS-ошибок, изменение состояния canvas во времени, переключение темы |

## Блок B. Реальные сценарии репозитория (`checks/*.py` и `code_action_scenario.py`)

| ID | Файл и строки | Что проверяет сейчас | Задача для `v0.0.9` |
|---|---|---|---|
| `REPO-01-real-scenario` | `checks/real_scenario.py:1-151` (`H-HERMES-ROOMS`) | `SubagentLaunchRequest(goal="Summarise the Hermes streaming contract")`, stream deltas, `DeliveryLedger`, `ControlSocket` (`Adapter` in-memory) | Прогнать как есть + добавить сквозной CLI-запуск с реальной моделью |
| `REPO-02-real-patch` | `checks/real_scenario_patch.py:1-150` (`L8-PATCH`) | `exact`, `ignore_indent`, `normalized_ws`, `replace_all`, `ambiguous_refused`, `already_applied`, `v4a_traversal_and_absolute_refused`, `no_trailing_newline` (зашит на `/srv/swarm-tmp`, `no_journal` заглушка) | Заменить `/srv/swarm-tmp` на `tempfile`, добавить прогон через `sqwidix run` с реальным `JournalingPort` |
| `REPO-03-self-dev` | `checks/self_dev_scenario.py:1-151` (`H-SELF-DEV`) | `OBSERVATIONS` (`37-43`), роли из `roles/local/*.md`, `converge`/`bounded`/`queue`/`guard` (скриптовый `SelfDevHooks`) | Прогнать как есть + проверить `sqwidix review` / `sqwidix cycle` с живой моделью |
| `REPO-04-code-action` | `backend/scripts/code_action_scenario.py:1-116` (`L8-CODE-ACTION`) | `RepoMapCache` (1001 файл, `max_chars=4000`), `execute_code` (`timeout_sec=0.5`, `memory_mb=128`, `network_off`) | Прогнать как есть + интегрировать в общий отчёт |
| `REPO-05-promptfoo-backlog` | `deploy/promptfoo/backlog-is-json.yaml:1-49` + `swarm_backlog_schema_v2.json` | Проверка структурированного JSON (`prompt: 'Верни backlog.json по схеме v2'`, сейчас `echo`-провайдер) | Подключить живой провайдер `sqwidix`/модель и проверить `is-json` по схеме v2 |
| `REPO-06-roles-eval-live` | `harness/tests/test_roles_eval_benchmark.py:127-160` + `fixtures/local_roles/{known_bug,clean_repo}/app.py` | Контур `@pytest.mark.live_eval` для роли `reviewer` (поиск path-traversal без ложных срабатываний) | Прогнать live-контур на `amazon-kokoleka` и сравнить с Hermes CLI |

## Блок C. Делегирование и сравнение (`[model]` vs `[model]+[model.mini]` vs Hermes CLI)

Прогон блоков A и B (плюс многофайловая инженерная задача с делегированием в `[model.mini]`) в конфигурациях:
1. `Sqwidix [model]` (`sqwidix run --mode ultra --json`)
2. `Sqwidix [model] + [model.mini]` (`spawn` / `wait_children` / `tier`)
3. `Hermes CLI` (`hermes chat -q ... -Q --yolo`)
4. `Gemini CLI` (при наличии рабочего API-ключа / аккаунта)

## Обязательные метрики в отчёте (`BENCHMARK-RESULTS.md`)

Для каждого запуска фиксируются:
- `pass/fail` (по автоматической проверке + визуальному рендеру для SVG/HTML)
- `exit_code` и `stop_reason`
- `wall_time_s`
- `steps`
- `tokens_in`, `tokens_out`, `reasoning_tokens` (если отдаёт провайдер), `cost_usd`
- `protocol_errors`, `retries`, `fallbacks`, `children_spawned`
- Путь к сохранённым артефактам (`pelican.svg`, `ogre.html`, скриншоты PNG, JSONL-трейс)
