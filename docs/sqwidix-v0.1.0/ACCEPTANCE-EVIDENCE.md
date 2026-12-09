# Sqwidix v0.1.0 — проверяемые критерии приёмки

**Статус на 9 декабря 2026: канонический корпус пройден, проверка черновика ожидается.** Базовый коммит из плана — `7b267d1`. Ветка — `v0.1.0-work`.

| Фаза | Критерии приёмки | Статус | Доказательство |
|---|---|---|---|
| `V10-P0` | `grep`/`search_text` в `actions.py`/`tools.py` (guard секретов + `redact_text` + `untrusted`); построчный `read` с отдельным ключом `ReadTracker`; нормализация плоского `finish` только для `finish`; `SQWIDIX_API_KEY=` в `config.py` + `model.py:81` + `test_roles_eval_benchmark.py:119` + Desktop; `skills_progressive.py` `LOGGER`; `mcp_call` `arguments`; `sqwidix init`/`run` first-run + удаление `/compact`, `local`, `--task` | Реализовано, точечные проверки прошли | 77 тестов инструментов, CLI, прав и MCP, ещё 8 тестов поиска, протокола и первого запуска. Четыре локальных guards прошли. Полная матрица указана в P4. |
| `V10-P1` | `BoundedSemaphore` в `ChildManager._run_batch` + тест потолка/отмены; `model_orchestrator.py` очищен от неиспользуемого движка без поломки `loop.py`; фиксы `harness_runtime.py`, `harness_control.py`, `harness_autopilot_status.py` | Реализовано, точечные проверки прошли | 6 тестов сложности, конкурентности, отмены и барьера записи; 2 теста снимка автопилота. Четыре локальных guards прошли. |
| `V10-P2` | `code_action.py` pre-probe `unshare --net -- true` + честный `network_disabled=False` (`REPO-04` `7/7`); `live_provider.py` + `test_roles_eval_benchmark.py` (`REPO-06` PASS); архивирован `checks/real_scenario.py`; удалены `controller/autopilot.py` и устаревшие `.patch`/Kokoleka-артефакты в `deploy/` | Реализовано и подтверждено | На `amazon-kokoleka` `REPO-04` прошёл 7/7 проверок. `REPO-06` с `MiniMax-M4` прошёл за 27,78 с. |
| `V10-P3` | `ModelConnectionForm.tsx` (пресеты, спойлер, `fallbackModelKeyId`, проверка `Model ID` в `model.test`), `StatusCard.tsx` (`.cy-*` CSS `44px`, RU-локализация, ARIA), `e2e-tauri` (`401/503/429`) + `provider.fallback` + `child.started`/`finished` в обоих E2E; разбиение `cli.py` и `chat_repl.py`, убран `zaebal_*` в `hooks.py`, обновлены `surfaces.py` и `skills_marketplace.py` | Реализовано и подтверждено | `amazon-kokoleka` подтвердил 27 Rust-тестов, 3 Electron E2E и реальный Tauri E2E. Оба клиента подтвердили смену маршрута и жизненный цикл субагента. Tauri вне Linux возвращает `unlock_unavailable`, Linux использует нативный диалог. |
| `V10-P4` | Бенчмарки (`CAN-01..03`, `REPO-02..06`, `Hermes`, `Gemini`) → `BENCHMARK-RESULTS.md`; версия `0.1.0`; матрица на `amazon-kokoleka`; четыре guard; три зелёных workflow; проверенный Draft Release | Draft Release проверен | Версия `0.1.0` в шести файлах. Четыре локальных guard, `REPO-02..06` и `[model] + [model.mini]` прошли. Все три канонических сценария и live-job nightly прошли на `3bc8c10`. Скачанный черновик сверён с манифестом и подписью тега. [Результаты бенчмарков](BENCHMARK-RESULTS.md) |

## Матрица на `amazon-kokoleka`

| Проверка | Результат |
|---|---|
| Ядро без `server_deps` и `live_eval` | 2420 тестов прошли, 59 исключены по маркерам |
| Self-install и Rust supervisor | 36 тестов прошли, 0 пропусков |
| Установка wheel | 5 тестов прошли, 0 пропусков |
| Harness `server_deps` и тесты бэкенда | 58 и 745 тестов прошли |
| PostgreSQL | Alembic `upgrade head → downgrade 0103 → upgrade head` прошёл |
| Desktop renderer | Typecheck и сборка прошли, 412 Vitest и 71 Chromium E2E прошли |
| Нативный Desktop | 27 Rust-тестов, 3 Electron E2E и Tauri E2E прошли |

На `2b2cdfc` повторно прошли 2420 тестов ядра и 36 тестов self-install. Electron и Tauri прошли нативные E2E с Python sidecar из `2b2cdfc`.

## GitHub Actions

В `acceptance.yml` прошли все пять задач, включая нативные Electron/Tauri E2E. [Запуск acceptance на `2b2cdfc`](https://github.com/drakezakuru/harness/actions/runs/48062543416)

Переход на MiniMax выявил два теста со старым пином в `test_live_provider_source.py`. Пин в тестах обновлён. Локальная точечная проверка источника пина и role eval дала 11 успешных тестов. [Первый запуск acceptance на `988ac12`](https://github.com/drakezakuru/harness/actions/runs/48067481101)

В `nightly.yml` сценарий HTTP 502 прошёл, live-eval завершился с `model_error`. [Запуск nightly на `3818df8`](https://github.com/drakezakuru/harness/actions/runs/48060901307)

На `2b2cdfc` локально прошли 58 точечных тестов MCP, хуков, разрешений и ожидания модели. `nightly.yml` снова подтвердил HTTP 502, live-eval завершился с `model_error`. [Запуск nightly на `2b2cdfc`](https://github.com/drakezakuru/harness/actions/runs/48062543565)

В `nightly.yml` на `988ac12` прошёл сценарий HTTP 502. Live-eval на `MiniMax-M4` завершился `model_error`; в это окно прямые запросы MiniMax вернули HTTP 429 с кодом `2056` и исчерпанным Token Plan. [Запуск nightly на `988ac12`](https://github.com/drakezakuru/harness/actions/runs/48067481336)

В `release-desktop.yml` пакеты ветки на `2b2cdfc` прошли сборку и проверку на x64 и arm64. `sha256sum --check` вернул 14/14 `OK`, `cosign verify-blob` вернул `Verified OK` для `refs/heads/v0.1.0-work`. [Журнал подписи](https://github.com/drakezakuru/harness/actions/runs/48062544107/job/147470558192)

На `c6ddb157f0c69c5c0231101d9cd038afeddeda71` прошли все пять задач acceptance и обе задачи nightly. Live-job на ZakAPI `opencode/deepseek-v4.1-flash-1017` выполнил тест за 27,70 с, `1 passed, 2 deselected`, статус 0. [Acceptance](https://github.com/drakezakuru/harness/actions/runs/48114977909) · [Live-job](https://github.com/drakezakuru/harness/actions/runs/48114977940/job/147649824664)

9 декабря 2026 на том же исходном SHA прошли проверка Markdown, secret scan (4410 файлов, 0 новых находок), проверка инвентаря имён и четыре его теста, проверка сгенерированных путей. На стенде preflight ZakAPI вернул HTTP 200 с финальным текстом. [Отдельные результаты CLI и артефактов](BENCHMARK-RESULTS.md)

Исправление контекста повторных ответов и формата протокола в `3bc8c104a26ef4799a36f2b2c0c68546a066eb7a`: 38 точечных тестов прошли на `amazon-kokoleka`. Четыре локальные проверки прошли. Все пять задач acceptance и обе задачи nightly прошли. Live-job выполнил `1 passed, 2 deselected in 16.99s` на ZakAPI с `status=0` в 14:20 UTC. [Acceptance](https://github.com/drakezakuru/harness/actions/runs/48322432203) · [Live-job](https://github.com/drakezakuru/harness/actions/runs/48322432111/job/148368329811)

Канонические сценарии на `3bc8c10` прошли с кодом 0, причиной `finish` и проверенными артефактами. Доказательства закреплены в релизном снимке. [Подробности живой приёмки](BENCHMARK-RESULTS.md)

## Проверенный черновик v0.1.0

9 декабря 2026 года проверен тег `v0.1.0`. SHA объекта аннотированного тега `ef7eb0d1ba71d9efe41830aa141640df15dc13f4`, SHA исходников `779f676ca306194a681b748b5f6ea4c6ae9754ec`. По API GitHub черновик сохранил статус `draft=true` и тег `v0.1.0`. В `acceptance.yml` прошли пять задач, в `nightly.yml` прошли HTTP 502 и live-job на ZakAPI (`1 passed, 2 deselected in 23.53s`, статус 0). [Acceptance](https://github.com/drakezakuru/harness/actions/runs/48324738383) · [Live-job](https://github.com/drakezakuru/harness/actions/runs/48324738607/job/148376629483) · [Сборка релиза](https://github.com/drakezakuru/harness/actions/runs/48324735230)

Из черновика скачаны 18 вложений через авторизованный `gh release download`. `sha256sum --check --strict SHA256SUMS` дал 14/14 `OK`. `cosign verify-blob` v2.6.1 подтвердил подпись с identity `https://github.com/drakezakuru/harness/.github/workflows/release-desktop.yml@refs/tags/v0.1.0` и issuer `https://token.actions.githubusercontent.com`. Версия во всех DEB `0.1.0`, архитектуры `amd64` и `arm64`. ELF обоих AppImage соответствует заявленной архитектуре. Оба скрипта запуска прошли `bash -n`. Гайд и приёмка во вложениях совпали с файлами тега. [Draft Release v0.1.0](https://github.com/drakezakuru/harness/releases/tag/untagged-0ad7c9b0057a2fce600b)
